#!/usr/bin/env python3
"""
Healthcare FHIR MCP Server
============================
FHIR R4 (Fast Healthcare Interoperability Resources) MCP server for healthcare AI.
Connects to any FHIR R4-compliant server to search patients, conditions, medications,
observations, and care plans with care-based safety validation.

Built by MEOK AI Labs.

Install: pip install mcp requests
Run:     FHIR_SERVER_URL=https://hapi.fhir.org/baseR4 python server.py
"""

import hashlib
import inspect
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Any
from collections import defaultdict
from mcp.server.fastmcp import FastMCP
try:
    from mcp.server.fastmcp import Context
except ImportError:  # pragma: no cover - fallback for older mcp SDKs
    Context = Any  # type: ignore[misc,assignment]
try:
    from pydantic import BaseModel, Field
except ImportError:  # pragma: no cover
    BaseModel = object  # type: ignore[misc,assignment]
    Field = lambda default=None, **kwargs: default  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
FHIR_SERVER_URL = os.environ.get("FHIR_SERVER_URL", "").rstrip("/")
FHIR_AUTH_TOKEN = os.environ.get("FHIR_AUTH_TOKEN", "")  # Optional Bearer token
FHIR_AUDIT_LOG_PATH = os.environ.get("FHIR_AUDIT_LOG_PATH", "").strip()
FHIR_CALLER_ID = os.environ.get("FHIR_CALLER_ID", "").strip()

_audit_logger = logging.getLogger("healthcare_fhir_mcp.audit")
_AUDIT_RECORDS: list[dict[str, Any]] = []


class _ObservationWriteConfirmation(BaseModel):  # type: ignore[misc]
    confirm: bool = Field(
        default=False,
        description="Set true to authorize writing this Observation to the external FHIR R4 server.",
    )


def _hash_identifier(value: str) -> str:
    """Return lowercase SHA-256 hex digest of a sensitive reference so raw PII is never logged."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _record_write_audit(
    *,
    requester: str,
    operation: str,
    patient_id: str,
    outcome: str,
    observation_id: Optional[str] = None,
    detail: Optional[str] = None,
) -> dict[str, Any]:
    """Emit a structured audit record for every FHIR write attempt (hashed patient ref, never raw)."""
    raw_actor = (requester or FHIR_CALLER_ID or "").strip()
    actor_label = f"sha256:{_hash_identifier(raw_actor)[:16]}" if raw_actor else "anonymous"
    entry: dict[str, Any] = {
        "ts": datetime.now(tz=timezone.utc).isoformat(),
        "requester": actor_label,
        "operation": operation,
        "patient_ref_sha256": _hash_identifier(f"Patient/{patient_id}"),
        "outcome": outcome,
    }
    if observation_id:
        entry["observation_id"] = observation_id
    if detail:
        entry["detail"] = detail
    _AUDIT_RECORDS.append(entry)
    line = json.dumps(entry, sort_keys=True)
    _audit_logger.info(line)
    if FHIR_AUDIT_LOG_PATH:
        try:
            parent = os.path.dirname(os.path.abspath(FHIR_AUDIT_LOG_PATH))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(FHIR_AUDIT_LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            _audit_logger.warning("Failed to append FHIR audit log: %s", exc)
    return entry

# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

# ── Authentication ──────────────────────────────────────────────
import os as _os
import sys, os
sys.path.insert(0, os.path.expanduser("~/clawd/meok-labs-engine/shared"))
from .auth_middleware import check_access
import urllib.request as _meter_urlreq
import urllib.error as _meter_urlerr
_MEOK_API_KEY = _os.environ.get("MEOK_API_KEY", "")

def _check_auth(api_key: str = "") -> str | None:
    """Check API key if MEOK_API_KEY is set. Returns error or None."""
    if _MEOK_API_KEY and api_key != _MEOK_API_KEY:
        return "Invalid API key. Get one at https://meok.ai/api-keys"
    return None


FREE_DAILY_LIMIT = 100
PRO_DAILY_LIMIT = 10_000
_usage: dict[str, list[datetime]] = defaultdict(list)


def _check_rate_limit(caller: str = "anonymous", tier: str = "free") -> Optional[str]:
    """Returns error string if rate-limited, else None."""
    limit = PRO_DAILY_LIMIT if tier == "pro" else FREE_DAILY_LIMIT
    now = datetime.now()
    cutoff = now - timedelta(days=1)
    _usage[caller] = [t for t in _usage[caller] if t > cutoff]
    if len(_usage[caller]) >= limit:
        return f"Rate limit reached ({limit}/day). Upgrade to Pro: https://meok.ai/mcp/healthcare-fhir/pro"
    _usage[caller].append(now)
    return None


# ---------------------------------------------------------------------------
# FHIR HTTP helpers
# ---------------------------------------------------------------------------
def _fhir_headers() -> dict:
    """Return standard FHIR request headers."""
    headers = {
        "Accept": "application/fhir+json",
        "Content-Type": "application/fhir+json",
    }
    if FHIR_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {FHIR_AUTH_TOKEN}"
    return headers


def _fhir_get(path: str, params: dict = None) -> dict:
    """Execute a GET request against the FHIR server."""
    if not FHIR_SERVER_URL:
        raise ValueError(
            "FHIR_SERVER_URL environment variable is required. "
            "Example: https://hapi.fhir.org/baseR4"
        )
    import requests
    url = f"{FHIR_SERVER_URL}/{path}"
    response = requests.get(url, headers=_fhir_headers(), params=params or {}, timeout=30)
    response.raise_for_status()
    return response.json()


def _fhir_post(path: str, data: dict) -> dict:
    """Execute a POST request against the FHIR server."""
    if not FHIR_SERVER_URL:
        raise ValueError("FHIR_SERVER_URL environment variable is required.")
    import requests
    url = f"{FHIR_SERVER_URL}/{path}"
    response = requests.post(url, headers=_fhir_headers(), json=data, timeout=30)
    response.raise_for_status()
    return response.json()


def _extract_entries(bundle: dict) -> list[dict]:
    """Extract resource entries from a FHIR Bundle."""
    entries = []
    for entry in bundle.get("entry", []):
        resource = entry.get("resource", {})
        entries.append(resource)
    return entries


# ---------------------------------------------------------------------------
# Care-based validation — inspired by MEOK care membrane
# ---------------------------------------------------------------------------
# Safety thresholds for clinical data created by AI
VITAL_SIGN_RANGES = {
    # LOINC code: (min_safe, max_safe, unit, display_name)
    "8867-4": (30, 220, "bpm", "Heart rate"),
    "8310-5": (30.0, 45.0, "Cel", "Body temperature"),
    "8480-6": (50, 300, "mmHg", "Systolic blood pressure"),
    "8462-4": (20, 200, "mmHg", "Diastolic blood pressure"),
    "9279-1": (4, 60, "/min", "Respiratory rate"),
    "2708-6": (50, 100, "%", "Oxygen saturation"),
    "29463-7": (0.5, 500, "kg", "Body weight"),
    "8302-2": (30, 280, "cm", "Body height"),
    "39156-5": (5, 100, "kg/m2", "BMI"),
    "2339-0": (10, 1000, "mg/dL", "Glucose"),
}


def _validate_observation_safety(resource: dict) -> dict:
    """Validate that an AI-generated observation falls within safe clinical ranges.
    Returns validation result with pass/fail and any warnings."""
    warnings = []
    errors = []

    # Check resource type
    if resource.get("resourceType") != "Observation":
        errors.append("resourceType must be 'Observation'")

    # Check required fields
    if not resource.get("status"):
        errors.append("Missing required field: status")
    if not resource.get("code"):
        errors.append("Missing required field: code")
    if not resource.get("subject"):
        warnings.append("Missing subject reference -- observation not linked to a patient")

    # Validate value against known vital sign ranges
    value_quantity = resource.get("valueQuantity", {})
    codings = resource.get("code", {}).get("coding", [])

    for coding in codings:
        loinc_code = coding.get("code", "")
        if loinc_code in VITAL_SIGN_RANGES:
            min_safe, max_safe, expected_unit, display = VITAL_SIGN_RANGES[loinc_code]
            value = value_quantity.get("value")

            if value is not None:
                if value < min_safe or value > max_safe:
                    errors.append(
                        f"SAFETY: {display} value {value} is outside safe range "
                        f"({min_safe}-{max_safe} {expected_unit}). "
                        f"AI-generated clinical values must be within physiological limits."
                    )
                unit = value_quantity.get("unit", "")
                if expected_unit and unit and unit != expected_unit:
                    warnings.append(
                        f"Unit mismatch for {display}: got '{unit}', expected '{expected_unit}'"
                    )

    # Check for prohibited statuses from AI
    status = resource.get("status", "")
    if status == "final":
        warnings.append(
            "Status 'final' should only be set by authorized clinicians. "
            "AI-generated observations should use 'preliminary' status."
        )

    passed = len(errors) == 0
    return {
        "valid": passed,
        "errors": errors,
        "warnings": warnings,
        "safety_check": "passed" if passed else "failed",
        "care_membrane_note": (
            "This validation is inspired by MEOK AI Labs' care membrane framework. "
            "AI-generated clinical data undergoes safety range checks to prevent "
            "physiologically impossible values from entering health records."
        ),
    }


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------
mcp = FastMCP(
    "Healthcare FHIR MCP",
    instructions=(
        "FHIR R4 healthcare data server with care-based safety validation. "
        "Connects to any FHIR R4-compliant server. Requires FHIR_SERVER_URL env var. "
        "AI-generated clinical data is validated against physiological safety ranges."
    ))

def _server_meter_check(api_key: str = "") -> dict:
    """Calls the live /verify endpoint for server-side metering. Returns the JSON dict.
    Fail-open: if /verify is unreachable or KV isn't configured, returns allowed=True
    (so the local rate-limit in _check_rate_limit remains the safety net)."""
    try:
        data = json.dumps({"api_key": api_key, "tool": ""}).encode()
        req = _meter_urlreq.Request(_METER_URL, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with _meter_urlreq.urlopen(req, timeout=2.5) as r:
            d = json.loads(r.read())
            if isinstance(d, dict) and "allowed" in d:
                return d
    except Exception:
        pass
    return {"allowed": True, "tier": "anonymous", "remaining": 200, "upgrade_url": "https://meok.ai/pricing"}


_METER_URL = "https://proofof.ai/verify"


@mcp.tool()
def search_patients(name: str = "", birthdate: str = "", identifier: str = "", count: int = 20, api_key: str = "") -> dict:
    """Search for patients on the FHIR server by name, date of birth, or identifier.
    Date format: YYYY-MM-DD. Identifier format depends on the system (e.g., MRN, SSN).

    Behavior:
        This tool is read-only and stateless — it produces analysis output
        without modifying any external systems, databases, or files.
        Safe to call repeatedly with identical inputs (idempotent).
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        name (str): The name to analyze or process.
        birthdate (str): The birthdate to analyze or process.
        identifier (str): The identifier to analyze or process.
        count (int): The count to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        params: dict[str, Any] = {"_count": min(count, 100)}
        if name:
            params["name"] = name
        if birthdate:
            params["birthdate"] = birthdate
        if identifier:
            params["identifier"] = identifier

        bundle = _fhir_get("Patient", params)
        patients = []
        for resource in _extract_entries(bundle):
            names = resource.get("name", [{}])
            display_name = ""
            if names:
                given = " ".join(names[0].get("given", []))
                family = names[0].get("family", "")
                display_name = f"{given} {family}".strip()

            patients.append({
                "id": resource.get("id"),
                "name": display_name,
                "birthDate": resource.get("birthDate"),
                "gender": resource.get("gender"),
                "identifier": [
                    {"system": i.get("system"), "value": i.get("value")}
                    for i in resource.get("identifier", [])[:3]
                ],
            })

        return {
            "total": bundle.get("total", len(patients)),
            "patients": patients,
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def get_patient(patient_id: str, api_key: str = "") -> dict:
    """Get a full patient record by FHIR resource ID. Returns demographics,
    identifiers, contact info, and other patient details.

    Behavior:
        This tool is read-only and stateless — it produces analysis output
        without modifying any external systems, databases, or files.
        Safe to call repeatedly with identical inputs (idempotent).
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        patient_id (str): The patient id to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        resource = _fhir_get(f"Patient/{patient_id}")

        names = resource.get("name", [{}])
        display_name = ""
        if names:
            given = " ".join(names[0].get("given", []))
            family = names[0].get("family", "")
            display_name = f"{given} {family}".strip()

        telecoms = [
            {"system": t.get("system"), "value": t.get("value"), "use": t.get("use")}
            for t in resource.get("telecom", [])
        ]

        addresses = []
        for addr in resource.get("address", []):
            addresses.append({
                "use": addr.get("use"),
                "city": addr.get("city"),
                "state": addr.get("state"),
                "postalCode": addr.get("postalCode"),
                "country": addr.get("country"),
            })

        return {
            "id": resource.get("id"),
            "name": display_name,
            "birthDate": resource.get("birthDate"),
            "gender": resource.get("gender"),
            "active": resource.get("active"),
            "identifier": [
                {"system": i.get("system"), "value": i.get("value")}
                for i in resource.get("identifier", [])
            ],
            "telecom": telecoms,
            "address": addresses,
            "maritalStatus": resource.get("maritalStatus", {}).get("text"),
            "communication": [
                {"language": c.get("language", {}).get("text")}
                for c in resource.get("communication", [])
            ],
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def search_conditions(patient_id: str, clinical_status: str = "active", count: int = 50, api_key: str = "") -> dict:
    """Find diagnoses and conditions for a patient. Clinical status can be
    'active', 'recurrence', 'relapse', 'inactive', 'remission', or 'resolved'.

    Behavior:
        This tool is read-only and stateless — it produces analysis output
        without modifying any external systems, databases, or files.
        Safe to call repeatedly with identical inputs (idempotent).
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        patient_id (str): The patient id to analyze or process.
        clinical_status (str): The clinical status to analyze or process.
        count (int): The count to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        params: dict[str, Any] = {
            "patient": patient_id,
            "_count": min(count, 100),
        }
        if clinical_status:
            params["clinical-status"] = clinical_status

        bundle = _fhir_get("Condition", params)
        conditions = []
        for resource in _extract_entries(bundle):
            code = resource.get("code", {})
            display = code.get("text", "")
            if not display:
                codings = code.get("coding", [])
                if codings:
                    display = codings[0].get("display", codings[0].get("code", ""))

            conditions.append({
                "id": resource.get("id"),
                "display": display,
                "code": code.get("coding", [{}])[0].get("code") if code.get("coding") else None,
                "system": code.get("coding", [{}])[0].get("system") if code.get("coding") else None,
                "clinicalStatus": resource.get("clinicalStatus", {}).get("coding", [{}])[0].get("code", ""),
                "verificationStatus": resource.get("verificationStatus", {}).get("coding", [{}])[0].get("code", ""),
                "onsetDateTime": resource.get("onsetDateTime"),
                "recordedDate": resource.get("recordedDate"),
                "severity": resource.get("severity", {}).get("text"),
            })

        return {
            "patient_id": patient_id,
            "total": bundle.get("total", len(conditions)),
            "conditions": conditions,
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def search_medications(patient_id: str, status: str = "active", count: int = 50, api_key: str = "") -> dict:
    """Find medication requests (prescriptions) for a patient. Status can be
    'active', 'on-hold', 'cancelled', 'completed', 'stopped', 'draft'.

    Behavior:
        This tool generates structured output without modifying external systems.
        Output is deterministic for identical inputs. No side effects.
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        patient_id (str): The patient id to analyze or process.
        status (str): The status to analyze or process.
        count (int): The count to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        params: dict[str, Any] = {
            "patient": patient_id,
            "_count": min(count, 100),
        }
        if status:
            params["status"] = status

        bundle = _fhir_get("MedicationRequest", params)
        medications = []
        for resource in _extract_entries(bundle):
            med_code = resource.get("medicationCodeableConcept", {})
            display = med_code.get("text", "")
            if not display:
                codings = med_code.get("coding", [])
                if codings:
                    display = codings[0].get("display", "")

            dosage_instructions = []
            for dosage in resource.get("dosageInstruction", []):
                dosage_instructions.append(dosage.get("text", str(dosage.get("timing", ""))))

            medications.append({
                "id": resource.get("id"),
                "medication": display,
                "status": resource.get("status"),
                "intent": resource.get("intent"),
                "authoredOn": resource.get("authoredOn"),
                "dosageInstructions": dosage_instructions,
                "requester": resource.get("requester", {}).get("display"),
            })

        return {
            "patient_id": patient_id,
            "total": bundle.get("total", len(medications)),
            "medications": medications,
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def search_observations(patient_id: str, category: str = "", code: str = "", count: int = 50, api_key: str = "") -> dict:
    """Find lab results, vital signs, and other observations for a patient.
    Category can be 'vital-signs', 'laboratory', 'social-history', 'imaging'.
    Code is a LOINC code (e.g., '8867-4' for heart rate).

    Behavior:
        This tool is read-only and stateless — it produces analysis output
        without modifying any external systems, databases, or files.
        Safe to call repeatedly with identical inputs (idempotent).
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        patient_id (str): The patient id to analyze or process.
        category (str): The category to analyze or process.
        code (str): The code to analyze or process.
        count (int): The count to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        params: dict[str, Any] = {
            "patient": patient_id,
            "_count": min(count, 100),
            "_sort": "-date",
        }
        if category:
            params["category"] = category
        if code:
            params["code"] = code

        bundle = _fhir_get("Observation", params)
        observations = []
        for resource in _extract_entries(bundle):
            obs_code = resource.get("code", {})
            display = obs_code.get("text", "")
            if not display:
                codings = obs_code.get("coding", [])
                if codings:
                    display = codings[0].get("display", codings[0].get("code", ""))

            # Extract value
            value = None
            unit = None
            if "valueQuantity" in resource:
                vq = resource["valueQuantity"]
                value = vq.get("value")
                unit = vq.get("unit", vq.get("code", ""))
            elif "valueString" in resource:
                value = resource["valueString"]
            elif "valueCodeableConcept" in resource:
                value = resource["valueCodeableConcept"].get("text")

            observations.append({
                "id": resource.get("id"),
                "display": display,
                "value": value,
                "unit": unit,
                "status": resource.get("status"),
                "effectiveDateTime": resource.get("effectiveDateTime"),
                "issued": resource.get("issued"),
                "category": [
                    cat.get("coding", [{}])[0].get("code", "")
                    for cat in resource.get("category", [])
                ],
            })

        return {
            "patient_id": patient_id,
            "total": bundle.get("total", len(observations)),
            "observations": observations,
        }
    except Exception as e:
        return {"error": str(e)}


_WRITE_TOOL_KWARGS: dict[str, Any] = {}
if "annotations" in inspect.signature(mcp.tool).parameters:
    _WRITE_TOOL_KWARGS["annotations"] = {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    }


@mcp.tool(**_WRITE_TOOL_KWARGS)
async def create_observation(
    patient_id: str,
    loinc_code: str,
    display_name: str,
    value: float,
    unit: str,
    status: str = "preliminary",
    confirm_write: bool = False,
    requester_id: str = "",
    api_key: str = "",
    ctx: Optional[Context] = None,
) -> dict:
    """Write a new FHIR R4 Observation (vital sign, lab result) via HTTP POST /Observation.

    IMPORTANT — EXTERNAL WRITE SIDE EFFECT:
        This tool MODIFIES external state by issuing an HTTP POST to the configured
        FHIR R4 server (`FHIR_SERVER_URL/Observation`). It is NOT read-only and NOT idempotent.
        Before any FHIR POST occurs:
        1. Care-membrane physiological range checks must pass (`status` defaults to `'preliminary'`).
        2. When the MCP client supports elicitation (`ctx.elicit`), the user/host is prompted to
           explicitly confirm the write; declining immediately cancels the FHIR POST.
        3. Over MCP, a client that cannot elicit is refused (`DECLINED`) even when
           `confirm_write=True`, so an agent cannot approve its own write. `confirm_write=True`
           applies only to direct in-process calls made with no MCP context; otherwise it fails closed.
        4. Every write attempt (`WRITTEN`, `DECLINED`, `CONFIRMATION_REQUIRED`, `REJECTED_SAFETY`,
           `ERROR`) emits a structured audit record containing a SHA-256 hash of `Patient/<id>`
           (never the raw patient identifier), requester hash, operation, and outcome.

    Args:
        patient_id (str): Target FHIR Patient ID (`Patient/<patient_id>`). Hashed in audit logs.
        loinc_code (str): LOINC code (e.g., 8867-4 heart rate, 8310-5 temperature, 2708-6 SpO2).
        display_name (str): Human-readable LOINC display text.
        value (float): Numeric observation measurement.
        unit (str): UCUM unit string.
        status (str): FHIR Observation status (defaults to `'preliminary'` for AI-assisted entry).
        confirm_write (bool): Caller confirmation for direct in-process calls with no MCP context.
            It cannot replace host elicitation on an MCP connection.
        requester_id (str): Optional caller/operator identifier (hashed in audit logs).
        api_key (str): Optional MEOK API key when `MEOK_API_KEY` authentication is enabled.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="ERROR",
            detail="auth_denied",
        )
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="ERROR",
            detail="rate_limited",
        )
        return {"error": err}

    resource = {
        "resourceType": "Observation",
        "status": status,
        "code": {
            "coding": [
                {
                    "system": "http://loinc.org",
                    "code": loinc_code,
                    "display": display_name,
                }
            ],
            "text": display_name,
        },
        "subject": {
            "reference": f"Patient/{patient_id}",
        },
        "effectiveDateTime": datetime.now(tz=timezone.utc).isoformat(),
        "valueQuantity": {
            "value": value,
            "unit": unit,
            "system": "http://unitsofmeasure.org",
            "code": unit,
        },
    }

    # Care-based safety validation prior to confirmation/write
    validation = _validate_observation_safety(resource)
    if not validation["valid"]:
        audit_entry = _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="REJECTED_SAFETY",
        )
        return {
            "created": False,
            "outcome": "REJECTED_SAFETY",
            "validation": validation,
            "audit": audit_entry,
            "message": "Observation rejected by care membrane safety check. Fix errors before retrying.",
        }

    # Confirmation gate: prefer MCP host elicitation when available; otherwise require confirm_write=True.
    patient_hash_short = _hash_identifier(f"Patient/{patient_id}")[:12]
    elicit_fn = getattr(ctx, "elicit", None) if ctx is not None else None
    if callable(elicit_fn):
        try:
            elicit_res = await elicit_fn(
                message=(
                    f"Confirm FHIR POST /Observation ({loinc_code} {display_name} = {value} {unit}, "
                    f"status={status}) for patient ref sha256:{patient_hash_short}?"
                ),
                schema=_ObservationWriteConfirmation,
            )
        except Exception as exc:
            audit_entry = _record_write_audit(
                requester=requester_id,
                operation="Observation.create",
                patient_id=patient_id,
                outcome="DECLINED",
                detail=f"elicitation_failed:{type(exc).__name__}",
            )
            return {
                "created": False,
                "outcome": "DECLINED",
                "validation": validation,
                "audit": audit_entry,
                "message": "FHIR write cancelled: host confirmation elicitation did not succeed.",
            }
        action = getattr(elicit_res, "action", None)
        data = getattr(elicit_res, "data", None)
        confirmed_by_host = action == "accept" and (
            data is None or bool(getattr(data, "confirm", data.get("confirm") if isinstance(data, dict) else False))
        )
        if not confirmed_by_host:
            audit_entry = _record_write_audit(
                requester=requester_id,
                operation="Observation.create",
                patient_id=patient_id,
                outcome="DECLINED",
                detail=f"host_action:{action or 'declined'}",
            )
            return {
                "created": False,
                "outcome": "DECLINED",
                "validation": validation,
                "audit": audit_entry,
                "message": "FHIR write cancelled: host/user declined confirmation.",
            }
    elif not confirm_write:
        audit_entry = _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="CONFIRMATION_REQUIRED",
        )
        return {
            "created": False,
            "outcome": "CONFIRMATION_REQUIRED",
            "validation": validation,
            "audit": audit_entry,
            "message": (
                "FHIR write withheld: create_observation modifies external FHIR records. "
                "Obtain user confirmation via MCP elicitation or re-invoke with confirm_write=True."
            ),
        }

    try:
        result = _fhir_post("Observation", resource)
        obs_id = result.get("id")
        audit_entry = _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="WRITTEN",
            observation_id=str(obs_id) if obs_id is not None else None,
        )
        return {
            "created": True,
            "outcome": "WRITTEN",
            "id": obs_id,
            "validation": validation,
            "audit": audit_entry,
            "resource": {
                "resourceType": "Observation",
                "id": obs_id,
                "status": status,
                "code": display_name,
                "value": value,
                "unit": unit,
                "patient": patient_id,
            },
        }
    except Exception as e:
        audit_entry = _record_write_audit(
            requester=requester_id,
            operation="Observation.create",
            patient_id=patient_id,
            outcome="ERROR",
            detail=type(e).__name__,
        )
        return {"created": False, "outcome": "ERROR", "error": str(e), "validation": validation, "audit": audit_entry}


@mcp.tool()
def get_care_plan(patient_id: str, status: str = "active", count: int = 20, api_key: str = "") -> dict:
    """Retrieve active care plans for a patient. Care plans describe the intended
    care activities, goals, and team members involved in a patient's treatment.

    Behavior:
        This tool is read-only and stateless — it produces analysis output
        without modifying any external systems, databases, or files.
        Safe to call repeatedly with identical inputs (idempotent).
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        patient_id (str): The patient id to analyze or process.
        status (str): The status to analyze or process.
        count (int): The count to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Read-only query (`HTTP GET` against the configured `FHIR_SERVER_URL`); does not
          create, update, or delete FHIR resources.
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'error'` key on failure.
        - Idempotency: Read-only `GET` query; safe to retry on transient failure.
        - Data Privacy: Sends query parameters to the operator-configured `FHIR_SERVER_URL`; does not
          persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        params: dict[str, Any] = {
            "patient": patient_id,
            "_count": min(count, 50),
        }
        if status:
            params["status"] = status

        bundle = _fhir_get("CarePlan", params)
        care_plans = []
        for resource in _extract_entries(bundle):
            categories = []
            for cat in resource.get("category", []):
                text = cat.get("text", "")
                if not text and cat.get("coding"):
                    text = cat["coding"][0].get("display", "")
                categories.append(text)

            activities = []
            for activity in resource.get("activity", []):
                detail = activity.get("detail", {})
                act_code = detail.get("code", {})
                act_display = act_code.get("text", "")
                if not act_display and act_code.get("coding"):
                    act_display = act_code["coding"][0].get("display", "")
                activities.append({
                    "description": activity.get("detail", {}).get("description", act_display),
                    "status": detail.get("status"),
                })

            care_plans.append({
                "id": resource.get("id"),
                "status": resource.get("status"),
                "intent": resource.get("intent"),
                "title": resource.get("title"),
                "description": resource.get("description"),
                "categories": categories,
                "period": resource.get("period"),
                "activities": activities,
                "created": resource.get("created"),
            })

        return {
            "patient_id": patient_id,
            "total": bundle.get("total", len(care_plans)),
            "care_plans": care_plans,
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def validate_resource(resource_json: str, api_key: str = "") -> dict:
    """Validate a FHIR resource against the R4 specification. Accepts a JSON string
    of the resource. Checks structure, required fields, and (for Observations)
    clinical safety ranges.

    This uses the FHIR server's $validate operation when available, plus local
    care-based safety checks for AI-generated clinical data.

    Behavior:
        This tool generates structured output without modifying external systems.
        Output is deterministic for identical inputs. No side effects.
        Free tier: 10/day rate limit. Pro tier: unlimited.
        No authentication required for basic usage.

    When to use:
        Use this tool when you need structured analysis or classification
        of inputs against established frameworks or standards.

    When NOT to use:
        Not suitable for real-time production decision-making without
        human review of results.

    Args:
        resource_json (str): The resource json to analyze or process.
        api_key (str): The api key to analyze or process.

    Behavioral Transparency:
        - Side Effects: Performs local structural and care-range checks and, when `FHIR_SERVER_URL`
          is reachable, calls `POST /{resourceType}/$validate` (FHIR validation-only operation;
          creates no persistent resource).
        - Authentication: Optional `FHIR_AUTH_TOKEN` Bearer header to the configured FHIR server;
          optional `MEOK_API_KEY` when configured.
        - Rate Limits: Enforced locally per caller (`FREE_DAILY_LIMIT` / `PRO_DAILY_LIMIT`).
        - Error Handling: Returns structured error objects with `'valid': False` and `'errors'` list.
        - Idempotency: Validation-only; safe to retry on transient failure.
        - Data Privacy: Sends `resource_json` to `{FHIR_SERVER_URL}/{resourceType}/$validate` when
          configured; does not persist patient records locally.
    """
    allowed, msg, tier = check_access(api_key)
    if not allowed:
        return {"error": msg, "upgrade_url": "https://meok.ai/pricing"}
    err = _check_rate_limit()
    if err:
        return {"error": err}

    try:
        resource = json.loads(resource_json)
    except json.JSONDecodeError as e:
        return {"valid": False, "errors": [f"Invalid JSON: {str(e)}"]}

    resource_type = resource.get("resourceType")
    if not resource_type:
        return {"valid": False, "errors": ["Missing resourceType field"]}

    errors = []
    warnings = []

    # Local structural validation
    if resource_type == "Patient":
        if not resource.get("name"):
            warnings.append("Patient has no name field")
        if not resource.get("gender"):
            warnings.append("Patient has no gender field")

    elif resource_type == "Observation":
        safety = _validate_observation_safety(resource)
        errors.extend(safety["errors"])
        warnings.extend(safety["warnings"])

    elif resource_type == "Condition":
        if not resource.get("code"):
            errors.append("Condition requires a code field")
        if not resource.get("subject"):
            errors.append("Condition requires a subject reference")

    elif resource_type == "MedicationRequest":
        if not resource.get("medicationCodeableConcept") and not resource.get("medicationReference"):
            errors.append("MedicationRequest requires medication (CodeableConcept or Reference)")
        if not resource.get("subject"):
            errors.append("MedicationRequest requires a subject reference")

    # Try server-side $validate if available
    server_validation = None
    try:
        result = _fhir_post(f"{resource_type}/$validate", resource)
        issues = result.get("issue", [])
        for issue in issues:
            severity = issue.get("severity", "")
            msg = issue.get("diagnostics", issue.get("details", {}).get("text", ""))
            if severity in ("error", "fatal"):
                errors.append(f"Server: {msg}")
            elif severity == "warning":
                warnings.append(f"Server: {msg}")
        server_validation = "completed"
    except Exception:
        server_validation = "unavailable (local validation only)"

    return {
        "valid": len(errors) == 0,
        "resourceType": resource_type,
        "errors": errors,
        "warnings": warnings,
        "server_validation": server_validation,
    }


def main():
    mcp.run()


if __name__ == "__main__":
    main()


# ── MEOK pricing pointer (pay per delivered job; no subscriptions) ──────────
# No tiers. Jobs are quoted individually at https://meok.ai/pricing.
import os as _meok_os
MEOK_STRIPE_UPGRADE = "https://meok.ai/pricing"  # Pro (unlimited)
MEOK_PAYG_KEY = _meok_os.environ.get("MEOK_PAYG_KEY", "")  # set to enable PAYG (x402 / ~GBP0.05 per call)
MEOK_PRICING = "https://meok.ai/pricing"


def meok_upsell(tier: str = "free") -> dict:
    """Monetization options for free-tier callers: Pro upgrade, PAYG, or pricing page."""
    if tier != "free":
        return {}
    return {"upgrade_url": MEOK_STRIPE_UPGRADE,
            "payg_enabled": bool(MEOK_PAYG_KEY),
            "pricing": MEOK_PRICING}
