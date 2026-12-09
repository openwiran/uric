"""E2SM-CCC codec helpers (O-RAN.WG3.E2SM-CCC, Cell Configuration and Control).

Unlike E2SM-KPM and E2SM-RC, E2SM-CCC messages are JSON documents carried as
UTF-8 bytes in the E2AP OCTET STRINGs. Builders return ``bytes`` ready to be
placed in E2AP messages; decoders return plain python structures.

The JSON is produced with ``json.dumps`` defaults (same key order and
separators as the srsRAN oran-sc-ric xApp framework), so a control request
built here is byte-identical to the one built by srsRAN for the same values.
"""

from __future__ import annotations

import json
from typing import Any, Optional, Sequence

from .asn import CodecError

SHORT_NAME = "ORAN-E2SM-CCC"
OID = "1.3.6.1.4.1.53148.1.1.2.4"

#: RIC control styles defined by E2SM-CCC
CONTROL_STYLES = {
    1: "Node Configuration and Control",
    2: "Cell Configuration and Control",
}

#: RIC report styles defined by E2SM-CCC
REPORT_STYLES = {
    1: "Node Configuration",
    2: "Cell Configuration",
}

O_RRM_POLICY_RATIO = "O-RRMPolicyRatio"


class CCCError(CodecError, ValueError):
    """Raised when an E2SM-CCC payload is not valid JSON."""


def is_ccc(oid: Optional[str], short_name: Optional[str] = None) -> bool:
    if oid and (oid == OID or oid.endswith(".2.4") and "53148" in oid):
        return True
    return bool(short_name and "CCC" in short_name.upper())


# --------------------------------------------------------------------------
# JSON <-> bytes
# --------------------------------------------------------------------------

def encode(obj: Any) -> bytes:
    """Serialize an E2SM-CCC message (``json.dumps`` defaults, UTF-8)."""
    return json.dumps(obj).encode("utf-8")


def decode(data: Optional[bytes]) -> Any:
    if data is None:
        return None
    try:
        return json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CCCError(f"invalid E2SM-CCC JSON payload: {exc}") from exc


# --------------------------------------------------------------------------
# Cells and policy members
# --------------------------------------------------------------------------

def plmn_json(mcc: str, mnc: str) -> dict:
    return {"mcc": str(mcc), "mnc": str(mnc)}


def nr_cell_identity(nci: int) -> str:
    """36-bit NR cell identity as the 9 hex digits used by E2SM-CCC (e.g. ``"00066C000"``)."""
    return f"{int(nci) & 0xFFFFFFFFF:09X}"


def cell_global_id(mcc: str, mnc: str, nr_cell_id: Any) -> dict:
    """E2SM-CCC ``cellGlobalId`` (NR). ``nr_cell_id`` is an int or a 9 hex digit string."""
    nci = nr_cell_identity(nr_cell_id) if isinstance(nr_cell_id, int) else str(nr_cell_id)
    return {"plmnIdentity": plmn_json(mcc, mnc), "nRCellIdentity": nci}


def rrm_policy_member(mcc: str, mnc: str, sst: int, sd: Optional[str] = None) -> dict:
    snssai: dict[str, Any] = {"sst": int(sst)}
    if sd is not None:
        snssai["sd"] = str(sd)
    return {"plmnId": plmn_json(mcc, mnc), "snssai": snssai}


def o_rrm_policy_ratio(members: Sequence[dict], min_ratio: int, max_ratio: int, dedicated_ratio: int,
                       resource_type: str = "PRB_DL") -> dict:
    """An ``O-RRMPolicyRatio`` RAN configuration structure (ratios in percent)."""
    return {"resourceType": resource_type, "rRMPolicyMemberList": list(members),
            "rRMPolicyMaxRatio": int(max_ratio), "rRMPolicyMinRatio": int(min_ratio),
            "rRMPolicyDedicatedRatio": int(dedicated_ratio)}


# --------------------------------------------------------------------------
# Control
# --------------------------------------------------------------------------

def control_header(style: int) -> bytes:
    """Control header: ``{"controlHeaderFormat": {"ricStyleType": style}}``."""
    return encode({"controlHeaderFormat": {"ricStyleType": int(style)}})


def configuration_structure(name: str, new_values: dict, old_values: Optional[dict] = None) -> dict:
    s: dict[str, Any] = {"ranConfigurationStructureName": name}
    if old_values is not None:
        s["oldValuesOfAttributes"] = {"ranConfigurationStructure": old_values}
    s["newValuesOfAttributes"] = {"ranConfigurationStructure": new_values}
    return s


def control_message_cells(cells: Sequence[tuple[dict, Sequence[dict]]]) -> bytes:
    """Cell level control message (style 2).

    ``cells`` is a list of ``(cellGlobalId, [configuration structure, ...])``,
    see :func:`cell_global_id` and :func:`configuration_structure`.
    """
    return encode({"controlMessageFormat": {"listOfCellsControlled": [
        {"cellGlobalId": cgi, "listOfConfigurationStructures": list(structs)} for cgi, structs in cells]}})


def control_message_node(structs: Sequence[dict]) -> bytes:
    """Node level control message (style 1)."""
    return encode({"controlMessageFormat": {"listOfConfigurationStructures": list(structs)}})


def o_rrm_policy_ratio_control(mcc: str, mnc: str, nr_cell_id: Any, sst: int, min_ratio: int, max_ratio: int,
                               dedicated_ratio: int, sd: Optional[str] = None) -> tuple[bytes, bytes]:
    """(control header, control message) setting the ``O-RRMPolicyRatio`` of one slice of one cell.

    Same document as the srsRAN oran-sc-ric ``control_o_rrm_policy_ratio``: the old
    values carry resource type ``PRB``, the new values ``PRB_DL``.
    """
    member = rrm_policy_member(mcc, mnc, sst, sd)
    old = o_rrm_policy_ratio([member], min_ratio, max_ratio, dedicated_ratio, resource_type="PRB_DL")
    new = o_rrm_policy_ratio([dict(member)], min_ratio, max_ratio, dedicated_ratio, resource_type="PRB_DL")
    msg = control_message_cells([(cell_global_id(mcc, mnc, nr_cell_id),
                                  [configuration_structure(O_RRM_POLICY_RATIO, new, old)])])
    return control_header(2), msg


def decode_control_header(data: bytes) -> dict:
    v = decode(data) or {}
    fmt = v.get("controlHeaderFormat", {})
    return {"style": fmt.get("ricStyleType"), "body": v}


def decode_control_message(data: bytes) -> dict:
    v = decode(data) or {}
    fmt = v.get("controlMessageFormat", {})
    return {"cells": fmt.get("listOfCellsControlled", []),
            "node_structures": fmt.get("listOfConfigurationStructures", []), "body": v}


def control_outcome(cells: Sequence[dict], received_ts: Optional[str] = None) -> bytes:
    """Control outcome (E2 node side): ``cells`` items as produced by :func:`outcome_cell`."""
    out: dict[str, Any] = {"listOfCellsControlled": list(cells)}
    if received_ts:
        out = {"receivedTimestamp": received_ts, **out}
    return encode({"controlOutcomeFormat": out})


def outcome_cell(cgi: dict, accepted: Sequence[dict] = (), failed: Sequence[dict] = ()) -> dict:
    return {"cellGlobalId": cgi, "listOfConfigurationStructuresAccepted": list(accepted),
            "listOfConfigurationStructuresFailed": list(failed)}


def decode_control_outcome(data: bytes) -> Any:
    return decode(data)


# --------------------------------------------------------------------------
# Report service (event trigger / action definition / indications)
# --------------------------------------------------------------------------

def event_trigger(style: int, body: Optional[dict] = None) -> bytes:
    """Event trigger definition: ``{"eventTriggerFormat": {"ricStyleType": style, ...body}}``."""
    return encode({"eventTriggerFormat": {"ricStyleType": int(style), **(body or {})}})


def action_definition(style: int, structures: Sequence[dict] = (), cells: Optional[Sequence[dict]] = None) -> bytes:
    """Action definition for report style 1 (node) or 2 (cell configuration)."""
    fmt: dict[str, Any] = {"ricStyleType": int(style)}
    if cells is not None:
        fmt["listOfCellLevelConfigurationStructuresForADF"] = list(cells)
    else:
        fmt["listOfNodeLevelConfigurationStructuresForADF"] = list(structures)
    return encode({"actionDefinitionFormat": fmt})


def decode_indication(header: bytes, message: bytes) -> dict:
    """Decoded indication: ``{"header": {...}, "message": {...}}``."""
    return {"header": decode(header), "message": decode(message)}


# --------------------------------------------------------------------------
# RAN function definition
# --------------------------------------------------------------------------

def ran_function_definition(name: dict, node_structures: Sequence[dict] = (), cells: Sequence[dict] = (),
                            report_styles: Sequence[dict] = (), control_styles: Sequence[dict] = (),
                            event_trigger_styles: Sequence[dict] = ()) -> bytes:
    """Encode an E2SM-CCC RAN function definition (E2 node side).

    ``name``: ``{"ranFunctionShortName", "ranFunctionE2SmOid", "ranFunctionDescription", "ranFunctionInstance"}``;
    ``node_structures``: ``[{"ranConfigurationStructureName": ..., "listOfSupportedAttributes": [...]}]``;
    ``cells``: ``[{"cellGlobalId": {...}, "listOfSupportedCellLevelRANConfigurationStructures": [...]}]``.
    """
    v: dict[str, Any] = {"ranFunctionName": name,
                         "listOfSupportedNodeLevelConfigurationStructures": list(node_structures),
                         "listOfCellsForRANFunctionDefinition": list(cells)}
    if event_trigger_styles:
        v["listOfSupportedEventTriggerStyles"] = list(event_trigger_styles)
    if report_styles:
        v["listOfSupportedReportStyles"] = list(report_styles)
    if control_styles:
        v["listOfSupportedControlStyles"] = list(control_styles)
    return encode(v)


def _attributes(struct: dict) -> list[str]:
    out = []
    for a in struct.get("listOfSupportedAttributes", []) or []:
        out.append(a.get("attributeName") if isinstance(a, dict) else str(a))
    return [a for a in out if a]


def decode_ran_function(data: bytes) -> dict:
    """Decode an E2SM-CCC RAN function definition into capabilities (JSON friendly)."""
    v = decode(data)
    if not isinstance(v, dict) or "ranFunctionName" not in v:
        raise CCCError("not an E2SM-CCC RAN function definition")
    n = v.get("ranFunctionName") or {}
    out: dict[str, Any] = {
        "service_model": "CCC",
        "name": {"short_name": n.get("ranFunctionShortName"), "oid": n.get("ranFunctionE2SmOid"),
                 "description": n.get("ranFunctionDescription"), "instance": n.get("ranFunctionInstance")},
        "node_structures": [{"name": s.get("ranConfigurationStructureName"), "attributes": _attributes(s)}
                            for s in v.get("listOfSupportedNodeLevelConfigurationStructures", []) or []],
        "cells": [], "event_trigger_styles": [], "report_styles": [], "control_styles": []}
    for c in v.get("listOfCellsForRANFunctionDefinition", []) or []:
        cgi = c.get("cellGlobalId") or {}
        plmn = cgi.get("plmnIdentity") or {}
        out["cells"].append({
            "cell_global_id": cgi, "plmn": f"{plmn.get('mcc', '')}{plmn.get('mnc', '')}",
            "nr_cell_identity": cgi.get("nRCellIdentity"),
            "structures": [{"name": s.get("ranConfigurationStructureName"), "attributes": _attributes(s)}
                           for s in c.get("listOfSupportedCellLevelRANConfigurationStructures", []) or []]})
    for key, dst in (("listOfSupportedEventTriggerStyles", "event_trigger_styles"),
                     ("listOfSupportedReportStyles", "report_styles"),
                     ("listOfSupportedControlStyles", "control_styles")):
        for s in v.get(key, []) or []:
            out[dst].append({"type": s.get("styleType", s.get("ricStyleType")), "name": s.get("styleName"),
                             **{k: s[k] for k in s if k not in ("styleType", "ricStyleType", "styleName")}})
    return out
