import asyncio
import json
import os
import sys
import os as _os
sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import tempfile
import types
import unittest
from unittest.mock import patch

# Ensure local repo root and shared auth middleware are importable
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.expanduser("~/clawd/meok-labs-engine/shared"))
os.chdir(REPO_ROOT)

# Provide a lightweight FastMCP stub when running unit tests in minimal environments without `mcp` installed
try:
    import mcp.server.fastmcp  # noqa: F401
except ImportError:
    mcp_mod = types.ModuleType("mcp")
    mcp_server_mod = types.ModuleType("mcp.server")
    fastmcp_mod = types.ModuleType("mcp.server.fastmcp")

    class _StubFastMCP:
        def __init__(self, name: str, instructions: str = ""):
            self.name = name
            self.instructions = instructions
            self.registered_tools: list[tuple[object, dict]] = []

        def tool(self, **kwargs):
            def _decorator(fn):
                self.registered_tools.append((fn, kwargs))
                return fn
            return _decorator

        def run(self):
            return None

    class _StubContext:
        pass

    fastmcp_mod.FastMCP = _StubFastMCP
    fastmcp_mod.Context = _StubContext
    mcp_server_mod.fastmcp = fastmcp_mod
    mcp_mod.server = mcp_server_mod
    sys.modules["mcp"] = mcp_mod
    sys.modules["mcp.server"] = mcp_server_mod
    sys.modules["mcp.server.fastmcp"] = fastmcp_mod


class _ElicitResult:
    def __init__(self, action: str, data=None):
        self.action = action
        self.data = data


class _MockContext:
    def __init__(self, result: _ElicitResult):
        self._result = result
        self.calls: list[dict] = []

    async def elicit(self, message: str, schema=None):
        self.calls.append({"message": message, "schema": schema})
        return self._result


class TestMCPImport(unittest.TestCase):
    def test_import_server(self):
        """Server module must import without errors."""
        from healthcare_fhir_mcp import server  # noqa: F401

    def test_mcp_or_server_object_exists(self):
        """FastMCP servers export 'mcp'; low-level servers export 'server'."""
        from healthcare_fhir_mcp import server as srv
        self.assertTrue(
            hasattr(srv, "mcp") or hasattr(srv, "server"),
            "Expected 'mcp' or 'server' object in server.py",
        )


class TestAuthMiddleware(unittest.TestCase):
    def test_check_access_allows_empty_key_as_free_tier(self):
        """Empty API key maps to FREE tier and is allowed."""
        from healthcare_fhir_mcp.auth_middleware import check_access, Tier
        allowed, msg, tier = check_access("")
        self.assertTrue(allowed)
        self.assertEqual(tier, Tier.FREE)
        self.assertIsInstance(msg, str)

    def test_check_access_returns_tuple(self):
        """check_access must return a 3-tuple."""
        from healthcare_fhir_mcp.auth_middleware import check_access
        result = check_access("")
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 3)


class TestCreateObservationSecurity(unittest.TestCase):
    def setUp(self):
        from healthcare_fhir_mcp import server as srv
        self.srv = srv
        self.srv._AUDIT_RECORDS.clear()
        self.srv._usage.clear()

    def test_create_observation_docstring_declares_external_write(self):
        """create_observation docstring and metadata must never claim to be read-only."""
        doc = self.srv.create_observation.__doc__ or ""
        self.assertIn("MODIFIES external state", doc)
        self.assertIn("POST", doc)
        self.assertNotIn("This tool is read-only", doc)
        self.assertNotIn("All processing happens locally", doc)

    def test_fails_closed_without_elicitation_or_confirm_write(self):
        """Without host elicitation and confirm_write=False, no FHIR POST occurs and audit is logged."""
        raw_patient = "pat-secret-998877"
        with patch.object(self.srv, "_fhir_post") as mock_post:
            res = asyncio.run(
                self.srv.create_observation(
                    patient_id=raw_patient,
                    loinc_code="8867-4",
                    display_name="Heart rate",
                    value=72.0,
                    unit="bpm",
                    confirm_write=False,
                    requester_id="clinician-alice",
                )
            )
            mock_post.assert_not_called()

        self.assertFalse(res["created"])
        self.assertEqual(res["outcome"], "CONFIRMATION_REQUIRED")
        self.assertEqual(len(self.srv._AUDIT_RECORDS), 1)
        serialized = json.dumps(self.srv._AUDIT_RECORDS[0])
        self.assertNotIn(raw_patient, serialized)
        self.assertNotIn("clinician-alice", serialized)
        self.assertEqual(len(self.srv._AUDIT_RECORDS[0]["patient_ref_sha256"]), 64)

    def test_elicitation_decline_blocks_write_even_if_confirm_write_true(self):
        """If MCP host elicitation declines, FHIR POST must NOT execute even when confirm_write=True."""
        raw_patient = "pat-decline-445566"
        ctx = _MockContext(_ElicitResult(action="decline", data={"confirm": False}))
        with patch.object(self.srv, "_fhir_post") as mock_post:
            res = asyncio.run(
                self.srv.create_observation(
                    patient_id=raw_patient,
                    loinc_code="8867-4",
                    display_name="Heart rate",
                    value=75.0,
                    unit="bpm",
                    confirm_write=True,
                    ctx=ctx,
                )
            )
            mock_post.assert_not_called()

        self.assertEqual(len(ctx.calls), 1)
        self.assertNotIn(raw_patient, ctx.calls[0]["message"])
        self.assertFalse(res["created"])
        self.assertEqual(res["outcome"], "DECLINED")
        self.assertEqual(self.srv._AUDIT_RECORDS[-1]["outcome"], "DECLINED")
        self.assertNotIn(raw_patient, json.dumps(self.srv._AUDIT_RECORDS[-1]))

    def test_elicitation_accept_executes_write_and_appends_hashed_audit_log(self):
        """Accepted MCP elicitation executes FHIR POST once and writes hashed audit entry."""
        raw_patient = "pat-accept-112233"
        ctx = _MockContext(_ElicitResult(action="accept", data={"confirm": True}))
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "audit.jsonl")
            with (
                patch.object(self.srv, "FHIR_AUDIT_LOG_PATH", log_path),
                patch.object(self.srv, "_fhir_post", return_value={"id": "obs-9001"}) as mock_post,
            ):
                res = asyncio.run(
                    self.srv.create_observation(
                        patient_id=raw_patient,
                        loinc_code="8867-4",
                        display_name="Heart rate",
                        value=68.0,
                        unit="bpm",
                        requester_id="dr-smith",
                        ctx=ctx,
                    )
                )
                mock_post.assert_called_once()

            self.assertTrue(res["created"])
            self.assertEqual(res["outcome"], "WRITTEN")
            self.assertEqual(res["id"], "obs-9001")
            with open(log_path, encoding="utf-8") as fh:
                raw_log = fh.read()
            self.assertNotIn(raw_patient, raw_log)
            self.assertNotIn("dr-smith", raw_log)
            parsed = json.loads(raw_log.strip())
            self.assertEqual(parsed["outcome"], "WRITTEN")
            self.assertEqual(parsed["observation_id"], "obs-9001")

    def test_care_membrane_rejects_unsafe_vital_before_write_and_audits(self):
        """Out-of-range vitals fail care membrane validation before elicitation/write and emit REJECTED_SAFETY."""
        raw_patient = "pat-unsafe-777"
        with patch.object(self.srv, "_fhir_post") as mock_post:
            res = asyncio.run(
                self.srv.create_observation(
                    patient_id=raw_patient,
                    loinc_code="8867-4",
                    display_name="Heart rate",
                    value=450.0,
                    unit="bpm",
                    confirm_write=True,
                )
            )
            mock_post.assert_not_called()

        self.assertFalse(res["created"])
        self.assertEqual(res["outcome"], "REJECTED_SAFETY")
        self.assertEqual(self.srv._AUDIT_RECORDS[-1]["outcome"], "REJECTED_SAFETY")
        self.assertNotIn(raw_patient, json.dumps(self.srv._AUDIT_RECORDS[-1]))


class TestHealthEndpoint(unittest.TestCase):
    def test_health_url_resolves(self):
        """Wrapper must expose /health."""
        import urllib.request
        try:
            resp = urllib.request.urlopen("http://localhost:8000/health", timeout=2)
            self.assertEqual(resp.status, 200)
        except Exception as e:
            self.skipTest(f"Server not running: {e}")


class TestNoSelfApprovalOverMCP(unittest.TestCase):
    """Over a real MCP session, a client without elicitation support must not be able to write,
    even when the agent passes confirm_write=True."""

    def test_non_eliciting_client_is_refused_even_with_confirm_write(self):
        try:
            from mcp.shared.memory import create_connected_server_and_client_session
        except ImportError:
            self.skipTest("mcp SDK with in-memory sessions not installed")
        from healthcare_fhir_mcp import server as srv
        if not hasattr(srv.mcp, "_mcp_server"):
            self.skipTest("FastMCP stub in use; no real MCP session available")

        async def run(confirm_write):
            async with create_connected_server_and_client_session(srv.mcp._mcp_server) as client:
                return await client.call_tool("create_observation", {
                    "patient_id": "synthetic-1", "loinc_code": "8867-4", "display_name": "Heart rate",
                    "value": 70, "unit": "/min", "confirm_write": confirm_write,
                })

        with patch.object(srv, "_fhir_post") as mock_post:
            for confirm_write in (False, True):
                result = asyncio.run(run(confirm_write))
                text = " ".join(getattr(c, "text", "") for c in result.content)
                self.assertIn('"DECLINED"', text, f"confirm_write={confirm_write}")
            mock_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
