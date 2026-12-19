"""MS-1: a lab from a Wi-Fi plan export, with live client nodes (LabDesk side).

The planner writes a ``labdesk-plan-export`` v1 file (wifi_export.plan_export): its access points and, per
planned client spot, the client's access point, the modelled throughput (low end), loss and a verdict.  Here:

* ``load_export`` reads and checks it: ``format`` + ``version`` (an unknown MAJOR version is refused; minor
  versions and unknown keys are kept), the token, the clients;
* ``check_fresh`` refuses an export whose token no longer matches the plan (the plan was redone since);
* ``condition_for`` turns one client into a CML link condition for the link between its AP node and its Alpine
  client node: bandwidth = the LOWER of the modelled down / up rates (CML conditions both directions alike, so
  the lab never comes out better than the model), loss, and latency / jitter only when the model gives them;
* ``condition_label`` is what every conditioned link is called: "emulated from model (±σ), scenario X".

What the lab shows is a network-services rehearsal (DHCP, DNS, throughput limits, loss) - never a radio
measurement; RF is verified only by a site survey.  Nothing here raises a planner verdict.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

FORMAT = "labdesk-plan-export"
MAJOR = 1
RF_NOTE = "Network-services rehearsal; RF verified only by site survey."
VERDICTS = ("pass", "weak", "none")


MAX_KBPS = 10_000_000                  # what CML's link conditioning takes (cml_api.LINK_CONDITION_LIMITS)
MAX_MS = 10_000


class ExportError(ValueError):
    pass


@dataclass
class PlanClient:
    spot_id: str
    device_id: str
    ap: str                            # the planner access point it uses
    band: str
    down_kbps_lo: float
    up_kbps_lo: float
    loss_pct: float
    latency_ms: float | None
    jitter_ms: float | None
    verdict: str
    connect: bool
    label: str
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class PlanExport:
    token: str
    generated_at: str
    site: str
    level: object
    unit: object
    scenario: str
    aps: list[dict]
    clients: list[PlanClient]
    raw: dict = field(default_factory=dict, repr=False)   # the whole file, unknown keys included

    def clients_by_ap(self) -> dict[str, list[PlanClient]]:
        out: dict[str, list[PlanClient]] = {}
        for c in self.clients:
            out.setdefault(c.ap, []).append(c)
        return out


def major(version) -> int:
    """1 -> 1, "1.2" -> 1; anything else is an ExportError."""
    try:
        return int(str(version).split(".", 1)[0])
    except (TypeError, ValueError):
        raise ExportError(f"not a version: {version!r}") from None


def _num(d: dict, k: str, where: str, *, lo: float = 0.0, hi: float | None = None, null: bool = False):
    v = d.get(k)
    if v is None and null:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ExportError(f"{where}: {k} must be a number")
    if v < lo or (hi is not None and v > hi):
        raise ExportError(f"{where}: {k}={v} is out of range")
    return float(v)


def load_export(src) -> PlanExport:
    """A plan export from a dict, JSON text or a path.  Raises ExportError with a sentence for the user."""
    if isinstance(src, dict):
        doc = src
    else:
        text = Path(src).read_text(encoding="utf-8") if isinstance(src, Path) or (
            isinstance(src, str) and not src.lstrip().startswith("{")) else src
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ExportError(f"not a JSON file ({e})") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ExportError("this is not a LabDesk plan export (format labdesk-plan-export)")
    m = major(doc.get("version"))
    if m != MAJOR:
        raise ExportError(f"plan export version {doc.get('version')} is not supported (this LabDesk reads version "
                          f"{MAJOR})" + (": update LabDesk" if m > MAJOR else ""))
    token = doc.get("token")
    if not isinstance(token, str) or not token:
        raise ExportError("the plan export has no token")
    clients = []
    for i, c in enumerate(doc.get("clients") or []):
        where = f"client {i + 1}"
        if not isinstance(c, dict):
            raise ExportError(f"{where}: not an object")
        for k in ("spot_id", "device_id", "ap"):
            if not isinstance(c.get(k), str) or not c.get(k):
                raise ExportError(f"{where}: {k} is missing")
        if c.get("verdict") not in VERDICTS:
            raise ExportError(f"{where}: verdict must be one of {', '.join(VERDICTS)}")
        if not isinstance(c.get("connect"), bool):
            raise ExportError(f"{where}: connect must be true or false")
        clients.append(PlanClient(
            c["spot_id"], c["device_id"], c["ap"], str(c.get("band") or ""),
            _num(c, "down_kbps_lo", where), _num(c, "up_kbps_lo", where), _num(c, "loss_pct", where, hi=100.0),
            _num(c, "latency_ms", where, hi=MAX_MS, null=True), _num(c, "jitter_ms", where, hi=MAX_MS, null=True),
            c["verdict"], c["connect"], str(c.get("label") or "emulated from model"), c))
    aps = [a for a in (doc.get("aps") or []) if isinstance(a, dict)]
    return PlanExport(token, str(doc.get("generated_at") or ""), str(doc.get("site") or ""), doc.get("level"),
                      doc.get("unit"), str(doc.get("scenario") or "default"), aps, clients, doc)


def current_token(site) -> str | None:
    """The planner's token for the plan as it is now (planner v1: wifi_export); None when this LabDesk has no
    planner that can tell (then freshness cannot be checked, and the UI says so)."""
    try:
        from . import wifi_export  # type: ignore[attr-defined]
    except ImportError:
        return None
    fn = getattr(wifi_export, "plan_token", None)
    if fn is None:
        return None
    try:
        return fn(site)
    except Exception:  # noqa: BLE001
        return None


def check_fresh(export: PlanExport, expected: str | None) -> bool:
    """Refuses (ExportError) an export whose token no longer matches the plan; False when it cannot be checked."""
    if expected is None:
        return False
    if export.token != expected:
        raise ExportError("this plan export is stale: the plan was redone after it was written. Export the plan "
                          "again and use the new file.")
    return True


def condition_for(c: PlanClient) -> dict | None:
    """The CML link condition for a client's link (None: the spot stays disconnected)."""
    if not c.connect:
        return None
    # 0 kbps would mean "no limit" to CML: 1 kbps instead; above CML's 10 Gbit/s ceiling the cap can only make the
    # lab worse than the model, never better
    body = {"bandwidth": min(MAX_KBPS, max(1, int(round(min(c.down_kbps_lo, c.up_kbps_lo))))), "loss": c.loss_pct}
    if c.latency_ms is not None:
        body["latency"] = int(round(c.latency_ms))
    if c.jitter_ms is not None:
        body["jitter"] = int(round(c.jitter_ms))
    return body


def warnings(export: PlanExport) -> list[str]:
    """Things in the export the user should see before building (nothing here is refused)."""
    out = []
    for c in export.clients:
        if c.connect and (c.verdict == "none" or c.loss_pct >= 100):
            out.append(f"{c.spot_id}: connected in the plan but modelled with no service (verdict {c.verdict}, "
                       f"loss {c.loss_pct:g} %)")
        if c.connect and min(c.down_kbps_lo, c.up_kbps_lo) > MAX_KBPS:
            out.append(f"{c.spot_id}: limited to 10 Gbit/s, the most CML can emulate")
    return out


def condition_label(c: PlanClient, export: PlanExport) -> str:
    base = c.label if c.label.startswith("emulated from model") else f"emulated from model ({c.label})"
    return f"{base}, scenario {export.scenario}"


def lab_record(export: PlanExport, applied: dict[str, dict]) -> dict:
    """What a lab keeps about the export it was built from (state.lab(...)["plan_export"])."""
    return {"token": export.token, "generated_at": export.generated_at, "site": export.site,
            "scenario": export.scenario, "note": RF_NOTE, "links": applied}
