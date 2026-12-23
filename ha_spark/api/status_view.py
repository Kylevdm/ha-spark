"""The ingress status projection behind ``GET api/status`` (Home, #854).

Pure, read-only display projection: an allowlisted copy of the plan's Now,
Next, Later and target (the same ``plan_block`` the integration's plan summary
uses, so the wording has one source; Later is added here only), the latest
checked SoC measurement, the integration link view and the mode facts. Nothing
here writes, opens a store or grants authority; every field is display-only.
Untrusted SoC masks every SoC-derived sentence with the one fixed
``plan_view._SOC_MASKED`` line before serialisation, and
``SocMeasurement.reason`` never reaches the payload: failure wording comes only
from ``plan_view._SOC_WARNINGS``. The link's pack telemetry block is
copied for Home under the same rules: null unless the link is connected, each
bank's reason turned into the one-source sentence, and every pack figure shown
per pack, never as a bank SoC.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from ha_spark.api.contract import plan_block
from ha_spark.authority import HoldRecord
from ha_spark.energy.models import ChargePlan
from ha_spark.energy.plan_view import _SOC_MASKED, _SOC_WARNINGS
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus

# A status value outside the fixed table still gets one fixed sentence; the
# measurement's own reason text is never shown.
_SOC_OTHER_REASON = "The battery reading could not be trusted."


@dataclass(frozen=True)
class SocProjection:
    """The latest checked SoC measurement, as Home shows it; display only.

    ``pct`` is the parsed percentage only when the measurement passed, so an
    untrusted reading that still carried a value is never shown as a number.
    ``observed_at`` is when the check ran; ``age_s`` is measured from it at
    request time, so the row always says how old the check is.
    """

    status: SocStatus
    pct: float | None
    observed_at: datetime

    @classmethod
    def from_measurement(cls, measurement: SocMeasurement) -> SocProjection:
        value = measurement.value if measurement.ok else None
        return cls(measurement.status, _finite(value, 1), measurement.observed_at)


def _finite(value: float | None, ndigits: int) -> float | None:
    """A rounded finite number, else None: one bad value never fails the view."""
    if value is None:
        return None
    try:
        rounded = round(float(value), ndigits)
    except (OverflowError, TypeError, ValueError):
        return None
    return rounded if math.isfinite(rounded) else None


def soc_reason(status: str | None) -> str | None:
    """The one-source SoC failure sentence; None while trusted or unknown."""
    if status is None or status == SocStatus.OK.value:
        return None
    try:
        return _SOC_WARNINGS[SocStatus(status)]
    except (KeyError, ValueError):
        return _SOC_OTHER_REASON


def _snapshot_untrusted(owner: object, link_state: object, native_status: object) -> bool:
    """Whether a connected integration's current snapshot doesn't vouch for the SoC."""
    return (owner == "integration" and link_state == "connected"
            and native_status != SocStatus.OK.value)


def soc_block(
    projection: SocProjection | None, *, now: datetime,
    authority_owner: object, link_state: object, native_status: object,
) -> dict[str, object]:
    """The latest measurement for the SoC row, gated to one source.

    The percentage is non-null only for a trusted reading, and on an
    integration-owned site only while the link is connected (owner pick: native
    SoC is shown only while connected and ok; the integration's own status
    decides trust, with no add-on age limit). There ``native_status``, the
    current snapshot's verdict, also hides the last check's figure and gives its
    own reason as soon as it isn't ok; it never supplies a figure. ``age_s`` is
    the request-time age of the check.
    """
    status = projection.status.value if projection is not None else None
    pct = projection.pct if projection is not None else None
    if authority_owner == "integration" and link_state != "connected":
        pct = None
    if _snapshot_untrusted(authority_owner, link_state, native_status):
        pct = None
        status = (native_status if isinstance(native_status, str)
                  else SocStatus.UNAVAILABLE.value)
    age_s = (
        max(0, int((now - projection.observed_at).total_seconds()))
        if projection is not None else None
    )
    return {"status": status, "pct": pct, "age_s": age_s, "reason": soc_reason(status)}


def _pack_rows(link: dict[str, object]) -> dict[str, object]:
    """The pack telemetry block as Home shows it (#968 D12); display only.

    The whole block is null unless the integration link is connected, the
    native SoC figure's rule (owner ruling 1). Each bank's reason code becomes
    the one-source ``soc_reason`` sentence, so no bank code reaches the
    browser; pack reason codes stay for Home's fixed word tables. The bank's
    own trust rides along for Home's source line. A trusted
    pack's readings are that pack's own, never a bank figure (ruling 2): the
    SoC row stays ``soc_block``'s.
    """
    if link.get("state") != "connected":
        if link.get("pack_telemetry") is None:
            return link
        return {**link, "pack_telemetry": None}
    packs = link.get("pack_telemetry")
    if not isinstance(packs, dict):
        return link
    blocks: dict[str, object] = {}
    for bank_id, bank in packs.items():
        if isinstance(bank, dict):
            reason = bank.get("reason")
            blocks[bank_id] = {**bank, "reason": soc_reason(
                reason if isinstance(reason, str) else None)}
    return {**link, "pack_telemetry": blocks}


def _fallback_block(authority: dict[str, Any]) -> dict[str, list[str]] | None:
    """The active fallback's causes as codes; None while off or unknown."""
    view = authority.get("fallback")
    if not isinstance(view, dict) or view.get("active") is not True:
        return None
    causes = view.get("causes")
    if not isinstance(causes, list):
        causes = []
    return {"causes": [cause for cause in causes if isinstance(cause, str)]}


def status_payload(
    *,
    plan: ChargePlan | None,
    plan_at: datetime | None,
    soc_observation_ok: bool,
    soc: SocProjection | None,
    link: dict[str, object],
    authority: dict[str, Any],
    now: datetime,
    timezone: str,
    min_soc: float,
    holds: Sequence[HoldRecord] = (),
    guard_limited: bool = False,
) -> dict[str, Any]:
    """The whole ``GET api/status`` payload; fixed field names, no raw text.

    ``plan_block`` is called with exactly the inputs ``plan_summary`` uses, plus
    ``include_later``, so a trusted Now/Next is byte-identical to the HA plan
    sensors' sentences for the same plan, holds and guard state. When SoC is not
    trusted all three sentences are replaced by the one fixed masked line before
    serialisation, and the target, the one SoC-derived number copied, is null.
    An integration's untrusted current snapshot masks them too, without waiting
    for the next check, so for up to a minute Home can hide what the summary
    still states. ``min_soc`` is the setting as it stands now, so it is there
    with no plan.
    """
    native_status = link.get("native_soc_status")
    snapshot_ok = not _snapshot_untrusted(
        link.get("authority_owner"), link.get("state"), native_status)
    block = plan_block(
        plan, plan_at, soc_observation_ok and snapshot_ok, now, timezone, tuple(holds),
        guard_limited=guard_limited, include_later=True,
    )
    mode_word = authority.get("mode")
    operating_mode = mode_word if isinstance(mode_word, str) else None
    owner = link.get("authority_owner")
    link_state = link.get("state")
    link = _pack_rows(link)
    # Nothing is being applied while the authority mode is unknown, an authority
    # save has failed, the ownership handshake is still pending or unknown, or
    # an integration-owned site is out of touch with the integration: the same
    # authority facts `AppState.agent_mode` reads as unknown, never shown as
    # applied. An owner word outside the settled pair fails closed too.
    applied = (
        operating_mode in ("observe", "protect", "optimise")
        and authority.get("save_failed") is not True
        and owner in ("addon", "integration")
        and not (owner == "integration" and link_state != "connected")
    )
    plan_view: dict[str, Any] | None
    if block is None:
        plan_view = None
    else:
        trusted = block["soc_trusted"] is True
        # The masked line replaces every sentence at once; everything else in
        # this projection (action, instant) states no SoC-derived figure.
        sentence = None if trusted else _SOC_MASKED
        status = cast(dict[str, object], block["status"])

        def change_view(key: str) -> dict[str, object] | None:
            change = cast(dict[str, object] | None, block[key])
            return None if change is None else {
                "at": change["at"],
                "action": change["action"],
                "sentence": sentence or change["reason"],
            }

        plan_view = {
            "now": {
                "action": status["action"],
                "sentence": sentence or status["reason"],
            },
            "next": change_view("next_change"),
            "later": change_view("later_change"),
            "target_pct": block["target_soc_pct"],
            "applied": applied,
            "fallback": _fallback_block(authority),
            "soc_trusted": trusted,
            "generated_at": block["computed_at"],
        }
    return {
        "plan": plan_view,
        "soc": {
            **soc_block(
                soc, now=now, authority_owner=owner, link_state=link_state,
                native_status=native_status,
            ),
            "min_pct": _finite(min_soc, 1),
        },
        "link": link,
        "mode": {"operating_mode": operating_mode, "authority": authority},
    }
