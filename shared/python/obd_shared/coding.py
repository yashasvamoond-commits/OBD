"""Stage -> tune -> deploy workflow for VW adaptation / coding records.

Safety model (why this file exists):

* **Risk tiers.** Every catalog feature is ``safe``, ``caution`` or
  ``restricted``.  ``restricted`` records (airbag, odometer, immobiliser,
  engine flashing) refuse to stage at all; ``caution`` requires an
  explicit ``confirm=True`` at *both* tune and deploy time.
* **Stage before tune.** Staging performs a live read of the record and
  freezes it as the profile's ``original_hex``.  Nothing is written to
  the car until :meth:`StageManager.deploy`.
* **Compare-and-swap deploy.** Deploy re-reads the record and refuses to
  write if it no longer matches the staged original (someone else - a
  dealer tool, another app - changed it in between).
* **Read-back verify + rollback.** After the write the record is read
  again; a mismatch raises and the backup is preserved.  Rollback
  writes ``original_hex`` back the same way.
* **Audit log.** Every stage/tune/deploy/rollback appends one JSON line
  to ``audit.log`` under the store directory.

Pure functions (:func:`apply_bit_change`, :func:`apply_enum_change`,
:func:`diff_hex`) carry the byte math so tests can exercise them without
a car.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from obd_shared.uds import UdsClient, UdsError, bytes_to_hex, hex_to_bytes

__all__ = [
    "TIERS",
    "StageError",
    "RiskViolation",
    "TuneProfile",
    "DeployResult",
    "Catalog",
    "TuneStore",
    "StageManager",
    "apply_bit_change",
    "apply_enum_change",
    "diff_hex",
    "load_catalog",
]

TIERS = ("safe", "caution", "restricted")

# Where the catalog JSON lives: packaged copy first (Android), repo copy
# second (desktop/tests).
def _default_catalog_path() -> Path:
    here = Path(__file__).resolve()
    packaged = here.parent / "data" / "vw_adaptations.json"
    if packaged.is_file():
        return packaged
    repo = here.parents[3] / "shared" / "definitions" / "vw_adaptations.json"
    return repo


def load_catalog(path: Optional[Path] = None) -> Dict[str, Any]:
    p = Path(path) if path else _default_catalog_path()
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)


class StageError(Exception):
    """Workflow misuse or a car-side failure during staging/deploy."""


class RiskViolation(StageError):
    """A restricted/caution gate stopped the operation."""


# ---------------------------------------------------------------------------
# pure byte-level edits
# ---------------------------------------------------------------------------

def apply_bit_change(original: bytes, byte_idx: int, bit: int,
                     on: bool) -> bytes:
    """Flip one bit of a long-coding record, copying everything else."""
    if byte_idx < 0 or byte_idx >= len(original):
        raise StageError(
            f"byte {byte_idx} outside record (length {len(original)})"
        )
    if not 0 <= bit <= 7:
        raise StageError(f"bit {bit} out of range 0-7")
    out = bytearray(original)
    if on:
        out[byte_idx] |= (1 << bit)
    else:
        out[byte_idx] &= ~(1 << bit)
    return bytes(out)


def apply_enum_change(original: bytes, encoding: Dict[str, Any],
                      value: int) -> bytes:
    """Write a small enum/int at ``encoding.offset`` of the record."""
    offset = int(encoding.get("offset", 0))
    width = int(encoding.get("width", 1))
    if offset < 0 or width < 1 or offset + width > len(original):
        raise StageError(
            f"enum field [{offset}:{offset + width}] outside record "
            f"(length {len(original)})"
        )
    if value < 0 or value >= (1 << (8 * width)):
        raise StageError(f"value {value} does not fit in {width} byte(s)")
    out = bytearray(original)
    for i in range(width):
        shift = 8 * (width - 1 - i)  # big-endian, matches UDS layout
        out[offset + i] = (value >> shift) & 0xFF
    return bytes(out)


def diff_hex(old: bytes, new: bytes) -> str:
    """``'41 0F -> 41 01'`` style summary for the UI."""
    a, b = bytes_to_hex(old), bytes_to_hex(new)
    if a == b:
        return f"{a} (no change)"
    return f"{a} -> {b}"


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------

@dataclass
class TuneProfile:
    key: str                     # feature key
    title: str
    module_id: str               # "0x17"
    tier: str
    path_index: int
    via: str                     # long_coding | channel | raw
    did: int                     # resolved DID (required to stage)
    original_hex: str            # frozen at stage time
    new_hex: str = ""            # set by tune()
    byte: Optional[int] = None
    bit: Optional[int] = None
    encoding: Dict[str, Any] = field(default_factory=dict)
    created: float = field(default_factory=time.time)
    tuned: bool = False

    def original(self) -> bytes:
        return hex_to_bytes(self.original_hex)

    def new(self) -> bytes:
        return hex_to_bytes(self.new_hex) if self.new_hex else b""


@dataclass
class DeployResult:
    feature: str
    did: int
    backup_hex: str
    written_hex: str
    verified: bool
    audit_id: str


class Catalog:
    def __init__(self, data: Dict[str, Any]):
        self.data = data
        self.modules: List[Dict[str, Any]] = data.get("modules", [])
        self.features: List[Dict[str, Any]] = data.get("features", [])
        self.guidance: Dict[str, str] = data.get("guidance", {})
        self.scan_ranges: List[Dict[str, str]] = data.get("did_scan_ranges", [])
        self._by_key = {f["key"]: f for f in self.features}
        self._mods = {m["id"]: m for m in self.modules}

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Catalog":
        return cls(load_catalog(path))

    def feature(self, key: str) -> Dict[str, Any]:
        try:
            return self._by_key[key]
        except KeyError:
            raise StageError(f"unknown feature {key!r}") from None

    def module(self, module_id: str) -> Dict[str, Any]:
        try:
            return self._mods[module_id]
        except KeyError:
            raise StageError(f"unknown module {module_id!r}") from None

    def path_for(self, feature: Dict[str, Any],
                 index: int = 0) -> Dict[str, Any]:
        paths = feature.get("paths") or []
        if not paths:
            raise StageError(
                f"{feature.get('key')}: no writable paths (restricted feature)"
            )
        if not 0 <= index < len(paths):
            raise StageError(f"path index {index} out of range")
        return paths[index]

    def features_by_tier(self) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {t: [] for t in TIERS}
        for f in self.features:
            out.get(f.get("tier", "safe"), out["safe"]).append(f)
        return out


# ---------------------------------------------------------------------------
# persistence: profiles, DID overrides, audit log
# ---------------------------------------------------------------------------

class TuneStore:
    """Filesystem home for staged profiles: ``<root>/vw_tunes``.

    * ``<root>/vw_tunes/<feature_key>.json`` - one staged profile per feature
    * ``<root>/vw_tunes/did_overrides.json`` - user-entered DIDs, remembered
    * ``<root>/vw_tunes/audit.log``         - append-only JSONL audit trail
    """

    def __init__(self, root: Path):
        self.dir = Path(root)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.overrides_path = self.dir / "did_overrides.json"
        self.audit_path = self.dir / "audit.log"
        self._overrides: Dict[str, str] = {}
        if self.overrides_path.is_file():
            try:
                self._overrides = json.loads(
                    self.overrides_path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                self._overrides = {}

    # -- DID overrides -----------------------------------------------------

    def get_override(self, key: str) -> Optional[int]:
        raw = self._overrides.get(key)
        if raw is None:
            return None
        try:
            return int(str(raw), 0)
        except ValueError:
            return None

    def set_override(self, key: str, did: int) -> None:
        self._overrides[key] = f"0x{did:04X}"
        self.overrides_path.write_text(
            json.dumps(self._overrides, indent=2), encoding="utf-8"
        )

    # -- profiles ----------------------------------------------------------

    def profile_path(self, key: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
        return self.dir / f"{safe}.json"

    def save_profile(self, profile: TuneProfile) -> None:
        self.profile_path(profile.key).write_text(
            json.dumps(asdict(profile), indent=2), encoding="utf-8"
        )

    def load_profile(self, key: str) -> TuneProfile:
        p = self.profile_path(key)
        if not p.is_file():
            raise StageError(f"nothing staged for {key!r} - stage first")
        return TuneProfile(**json.loads(p.read_text(encoding="utf-8")))

    def drop_profile(self, key: str) -> None:
        p = self.profile_path(key)
        if p.is_file():
            p.unlink()

    def list_profiles(self) -> List[str]:
        return sorted(
            p.stem for p in self.dir.glob("*.json")
            if p.name != "did_overrides.json"
        )

    # -- audit -------------------------------------------------------------

    def audit(self, action: str, **fields: Any) -> str:
        entry = {"ts": time.time(), "iso": time.strftime(
            "%Y-%m-%dT%H:%M:%S%z"), "action": action}
        entry.update(fields)
        with open(self.audit_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry["iso"]

    def tail_audit(self, n: int = 8) -> List[Dict[str, Any]]:
        if not self.audit_path.is_file():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        out: List[Dict[str, Any]] = []
        for line in lines[-n:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


# ---------------------------------------------------------------------------
# the workflow itself
# ---------------------------------------------------------------------------

class StageManager:
    """Drives one module link through stage/tune/deploy/rollback.

    ``client_factory(module_id) -> UdsClient`` is provided by the app
    (it wires the real ELM327 exchange); tests pass a fake.
    """

    def __init__(self, catalog: Catalog, store: TuneStore,
                 client_factory: Callable[[str], UdsClient]):
        self.catalog = catalog
        self.store = store
        self._client_factory = client_factory

    # -- helpers -----------------------------------------------------------

    def resolve_did(self, feature_key: str, path: Dict[str, Any]) -> int:
        """DID for a path: override > catalog > raise."""
        override = self.store.get_override(feature_key)
        if override is not None:
            return override
        raw = path.get("did")
        if raw is None:
            raise StageError(
                f"DID not set for {feature_key!r} - copy it from your VCDS "
                "label file / OBDeleven info and save it in the DID field"
            )
        return int(str(raw), 0)

    def _check_tier(self, feature: Dict[str, Any], stage: bool) -> None:
        tier = feature.get("tier", "safe")
        if tier == "restricted":
            raise RiskViolation(
                f"{feature.get('title')}: restricted - {feature.get('effect', '')}"
            )
        if stage and feature.get("read_only"):
            raise RiskViolation(
                f"{feature.get('title')}: read-only feature, nothing to stage"
            )

    # -- read (always safe) ------------------------------------------------

    def read_record(self, feature_key: str, path_index: int = 0) -> bytes:
        feature = self.catalog.feature(feature_key)
        path = self.catalog.path_for(feature, path_index)
        did = self.resolve_did(feature_key, path)
        client = self._client_factory(feature["module"])
        return client.read_did(did)

    # -- stage -------------------------------------------------------------

    def stage(self, feature_key: str, path_index: int = 0) -> TuneProfile:
        feature = self.catalog.feature(feature_key)
        self._check_tier(feature, stage=True)
        path = self.catalog.path_for(feature, path_index)
        did = self.resolve_did(feature_key, path)
        client = self._client_factory(feature["module"])

        # Ignition/session hygiene: extended session, then read.  Modules
        # that answer reads without a session switch simply carry on.
        try:
            client.session_control(0x03)
        except UdsError:
            pass
        original = client.read_did(did)

        profile = TuneProfile(
            key=feature_key,
            title=feature.get("title", feature_key),
            module_id=feature["module"],
            tier=feature.get("tier", "safe"),
            path_index=path_index,
            via=path.get("via", "long_coding"),
            did=did,
            original_hex=bytes_to_hex(original),
            byte=path.get("byte"),
            bit=path.get("bit"),
            encoding=path.get("encoding") or {},
        )
        self.store.save_profile(profile)
        self.store.audit(
            "stage", feature=feature_key, module=feature["module"],
            did=f"0x{did:04X}", original=profile.original_hex,
            tier=profile.tier,
        )
        return profile

    # -- tune (pure, no bus writes) ---------------------------------------

    def tune(self, feature_key: str, *,
             value: Optional[int] = None,
             byte_idx: Optional[int] = None,
             bit: Optional[int] = None,
             on: Optional[bool] = None,
             bytes_hex: Optional[str] = None,
             confirm: bool = False) -> TuneProfile:
        profile = self.store.load_profile(feature_key)
        if profile.tier == "caution" and not confirm:
            raise RiskViolation(
                f"{profile.title}: caution-tier change - pass confirm=True "
                "once you have double-checked the byte/bit"
            )
        original = profile.original()

        if bytes_hex is not None:
            new = hex_to_bytes(bytes_hex)
            if len(new) != len(original):
                raise StageError(
                    f"record length changed ({len(original)} -> {len(new)}); "
                    "a tune must keep the record length"
                )
        elif on is not None or (byte_idx is not None and bit is not None):
            new = apply_bit_change(
                original,
                profile.byte if byte_idx is None else byte_idx,
                profile.bit if bit is None else bit,
                on if on is not None else True,
            )
        elif value is not None:
            # enum channel: caller resolves the option name to its int.
            new = apply_enum_change(original, profile.encoding or {}, value)
        else:
            raise StageError("tune needs value, byte/bit/on, or bytes_hex")

        if new == original:
            raise StageError("tune produces no change - nothing to deploy")

        profile.new_hex = bytes_to_hex(new)
        profile.tuned = True
        self.store.save_profile(profile)
        self.store.audit(
            "tune", feature=feature_key,
            original=profile.original_hex, new=profile.new_hex,
            diff=diff_hex(original, new),
        )
        return profile

    # -- deploy ------------------------------------------------------------

    def deploy(self, feature_key: str, *,
               confirm: bool = False) -> DeployResult:
        profile = self.store.load_profile(feature_key)
        feature = self.catalog.feature(feature_key)
        self._check_tier(feature, stage=False)
        if not profile.tuned or not profile.new_hex:
            raise StageError(f"{feature_key}: stage and tune first")
        if profile.tier == "caution" and not confirm:
            raise RiskViolation(
                f"{profile.title}: caution-tier deploy - confirm=True required"
            )

        client = self._client_factory(profile.module_id)
        try:
            client.session_control(0x03)
        except UdsError:
            pass  # some modules answer writes without a session switch

        original = profile.original()
        new = profile.new()

        # 1) compare-and-swap: the record must still be what we staged.
        current = client.read_did(profile.did)
        if current != original:
            self.store.audit(
                "deploy_refused", feature=feature_key,
                reason="record changed since stage",
                staged=profile.original_hex, current=bytes_to_hex(current),
            )
            raise StageError(
                "record changed since it was staged "
                f"({diff_hex(original, current)}) - re-stage before deploying"
            )

        # 2) write + read-back verify.
        try:
            client.write_did(profile.did, new)
        except UdsError as exc:
            self.store.audit("deploy_failed", feature=feature_key,
                             stage="write", error=str(exc))
            raise StageError(f"write rejected: {exc}") from exc

        try:
            readback = client.read_did(profile.did)
        except UdsError as exc:
            self.store.audit("deploy_failed", feature=feature_key,
                             stage="readback", error=str(exc),
                             backup=profile.original_hex)
            raise StageError(
                f"write sent but read-back failed ({exc}); backup preserved: "
                f"{profile.original_hex}"
            ) from exc

        verified = readback == new
        audit_id = self.store.audit(
            "deploy", feature=feature_key, did=f"0x{profile.did:04X}",
            backup=profile.original_hex, written=profile.new_hex,
            readback=bytes_to_hex(readback), verified=verified,
        )
        if not verified:
            raise StageError(
                f"module kept a different value ({bytes_to_hex(readback)}); "
                f"original backup: {profile.original_hex}"
            )
        return DeployResult(
            feature=feature_key, did=profile.did,
            backup_hex=profile.original_hex, written_hex=profile.new_hex,
            verified=True, audit_id=audit_id,
        )

    # -- rollback ----------------------------------------------------------

    def rollback(self, feature_key: str) -> DeployResult:
        profile = self.store.load_profile(feature_key)
        client = self._client_factory(profile.module_id)
        original = profile.original()

        try:
            client.session_control(0x03)
        except UdsError:
            pass

        current = client.read_did(profile.did)
        if current == original:
            self.store.audit("rollback", feature=feature_key,
                             note="already at original", verified=True)
            return DeployResult(
                feature=feature_key, did=profile.did,
                backup_hex=profile.original_hex,
                written_hex=profile.original_hex, verified=True,
                audit_id="noop",
            )

        client.write_did(profile.did, original)
        readback = client.read_did(profile.did)
        verified = readback == original
        audit_id = self.store.audit(
            "rollback", feature=feature_key, did=f"0x{profile.did:04X}",
            restored=profile.original_hex, readback=bytes_to_hex(readback),
            verified=verified,
        )
        if not verified:
            raise StageError(
                f"rollback read-back mismatch ({bytes_to_hex(readback)})"
            )
        self.store.drop_profile(feature_key)
        return DeployResult(
            feature=feature_key, did=profile.did,
            backup_hex=profile.original_hex,
            written_hex=profile.original_hex, verified=True,
            audit_id=audit_id,
        )

    # -- discovery (read-only) --------------------------------------------

    def scan_dids(self, module_id: str) -> Dict[int, Optional[bytes]]:
        """Read-only sweep of the catalog's safe scan ranges."""
        ranges = self.catalog.scan_ranges
        dids: List[int] = []
        for r in ranges:
            start = int(str(r["start"]), 0)
            end = int(str(r["end"]), 0)
            dids.extend(range(start, end + 1))
        client = self._client_factory(module_id)
        try:
            client.session_control(0x03)
        except UdsError:
            pass
        return client.read_dids(dids)
