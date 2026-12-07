"""Offline contract tests; no SDK installation, credentials or network needed."""

import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Keep this suite runnable with the standard library before Integrator installs Dify.
sdk = types.ModuleType("dify_plugin")
sdk.Plugin = type("Plugin", (), {})
sdk.DifyPluginEnv = type("DifyPluginEnv", (), {})


class FakeTool:
    def create_json_message(self, value):
        return value

    def create_text_message(self, text):
        return {"text": text}

    def create_blob_message(self, blob, meta=None):
        return {"blob": blob, "meta": meta}


sdk.Tool = FakeTool
sdk.ToolProvider = type("ToolProvider", (), {})
entities = types.ModuleType("dify_plugin.entities")
tool_entity = types.ModuleType("dify_plugin.entities.tool")
tool_entity.ToolInvokeMessage = dict
errors = types.ModuleType("dify_plugin.errors")
tool_error = types.ModuleType("dify_plugin.errors.tool")
tool_error.ToolProviderCredentialValidationError = ValueError
sys.modules.update({
    "dify_plugin": sdk,
    "dify_plugin.entities": entities,
    "dify_plugin.entities.tool": tool_entity,
    "dify_plugin.errors": errors,
    "dify_plugin.errors.tool": tool_error,
})

import main  # noqa: E402
from tools.ai_extract import AiExtractTool  # noqa: E402
from tools.contact import ContactTool  # noqa: E402
from tools.markdown import MarkdownTool  # noqa: E402


KEY = "fake-secret-rapidapi-key"
TT_KEY = "tt_test_" + "f" * 32


class Response(io.BytesIO):
    def __init__(self, status, payload, headers=None):
        super().__init__(json.dumps(payload).encode("utf-8"))
        self.status = status
        self.headers = headers or {}


class ToolsTest(unittest.TestCase):
    def invoke(self, cls, params, status=200, payload=None):
        tool = cls()
        tool.runtime = types.SimpleNamespace(credentials={"rapidapi_key": KEY})
        if payload is None:
            payload = {"success": True, "url": "https://example.com"}
        with patch.object(main, "_open", return_value=Response(status, payload)) as opener:
            result = list(tool._invoke(params))[0]
        return result, opener.call_args.args[0]

    def test_contact_request_and_fields(self):
        data = {"success": True, "primaryEmail": "hello@example.com", "phones": ["+12025550100"]}
        result, request = self.invoke(ContactTool, {"url": "example.com", "maxPages": 2,
                                                    "render": "never", "irrelevant": "ignored"}, payload=data)
        self.assertEqual(request.full_url, "https://website-contact-extractor1.p.rapidapi.com/api/v1/contacts")
        self.assertEqual(json.loads(request.data), {"url": "example.com", "maxPages": 2, "render": "never"})
        self.assertEqual(request.get_header("X-rapidapi-key"), KEY)
        self.assertEqual(result["rows"][0]["primaryEmail"], "hello@example.com")

    def test_ai_extract_request_shape(self):
        result, request = self.invoke(AiExtractTool, {"url": "https://example.com", "fields": ["title"],
                                                     "instructions": "Short", "maxPages": 8})
        self.assertTrue(result["success"])
        self.assertEqual(request.full_url, "https://ai-web-data-extractor-api-any-page-to-structured-json.p.rapidapi.com/api/v1/ai-extract")
        self.assertEqual(json.loads(request.data), {"url": "https://example.com", "fields": ["title"], "instructions": "Short"})

    def test_markdown_request_shape(self):
        _, request = self.invoke(MarkdownTool, {"url": "example.com", "format": "markdown",
                                                        "maxChars": 1200, "fields": ["ignored"]})
        self.assertEqual(request.full_url, "https://web-to-markdown-for-llms.p.rapidapi.com/api/v1/markdown")
        self.assertEqual(json.loads(request.data), {"url": "example.com", "format": "markdown", "maxChars": 1200})

    def test_hosts_fixed_and_no_redirect(self):
        for cls in (ContactTool, AiExtractTool, MarkdownTool):
            _, request = self.invoke(cls, {"url": "example.com", "host": "attacker.example"})
            self.assertIn(request.host, set(main.HOSTS.values()))
            self.assertNotIn("attacker", request.full_url)
            self.assertEqual(request.get_header("X-rapidapi-host"), request.host)
        self.assertIsNone(main._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://attacker.example"))

    def test_manifest_submission_fields(self):
        manifest = (ROOT / "manifest.yaml").read_text(encoding="utf-8")
        for field in (f"version: {main.PLUGIN_VERSION}", "type: plugin", "author: tidytools",
                      "name: tidytools", "privacy: PRIVACY.md", "icon: icon.svg",
                      "entrypoint: main"):
            self.assertIn(field, manifest)
        self.assertTrue((ROOT / "_assets" / "icon.svg").is_file())
        self.assertTrue((ROOT / "PRIVACY.md").is_file())

    def test_marketplace_precheck_fields(self):
        # langgenius/dify-marketplace-toolkit blocks a PR without repo/contact, with
        # dify_plugin < 0.9.0, or with a README lacking a source link or containing CJK.
        manifest = (ROOT / "manifest.yaml").read_text(encoding="utf-8")
        for field in ("repo: https://github.com/tidytools/", "contact: tidytools@yukai.uk",
                      "minimum_dify_version: 1.6.0"):
            self.assertIn(field, manifest)
        self.assertEqual((ROOT / "requirements.txt").read_text(encoding="utf-8").strip(), "dify_plugin>=0.9.0,<1")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("https://github.com/tidytools/dify-plugin-tidytools", readme)
        self.assertFalse(any("㐀" <= ch <= "鿿" for ch in readme))

    def test_every_tool_has_fixed_source_marker(self):
        for cls in (ContactTool, AiExtractTool, MarkdownTool):
            _, request = self.invoke(cls, {"url": "example.com", "source": "attacker"})
            self.assertEqual(request.get_header("User-agent"), f"tidytools-dify/{main.PLUGIN_VERSION}")
            self.assertEqual(request.get_header("X-tidytools-source"), "dify")
            self.assertNotIn("source", json.loads(request.data))

    def http_error(self, status, body=None):
        if body is None:
            body = {"message": KEY}
        error = HTTPError("https://example.invalid", status, "failure", {}, io.BytesIO(json.dumps(body).encode()))
        with patch.object(main, "_open", side_effect=error):
            return main.call_api("contact", {"url": "example.com"}, {"rapidapi_key": KEY})

    def test_422_target_failure(self):
        result = self.http_error(422)
        self.assertEqual(result["error"]["code"], "target_failed")
        self.assertEqual(result["rows"], [])

    def test_401_credential(self):
        result = self.http_error(401)
        self.assertEqual(result["error"]["code"], "invalid_credential")
        self.assertEqual(result["rows"], [])

    def test_403_subscription_has_no_success_rows(self):
        result = self.http_error(403)
        self.assertEqual(result["error"]["code"], "subscription_required")
        self.assertIn("Subscribe", result["error"]["message"])
        self.assertEqual(result["rows"], [])

    def test_429_quota(self):
        result = self.http_error(429)
        self.assertEqual(result["error"]["code"], "quota_exceeded")
        self.assertEqual(result["rows"], [])

    def test_key_never_in_success_or_error(self):
        payload = {"success": True, "message": "echo " + KEY, "nested": [KEY]}
        result, _ = self.invoke(ContactTool, {"url": "example.com"}, payload=payload)
        self.assertNotIn(KEY, json.dumps(result))
        for status in (401, 403, 422, 429, 500):
            self.assertNotIn(KEY, json.dumps(self.http_error(status)))

    def test_missing_key_does_not_open_network(self):
        with patch.object(main, "_open") as opener:
            result = main.call_api("contact", {"url": "example.com"}, {})
        opener.assert_not_called()
        self.assertEqual(result["error"]["code"], "missing_credential")

    # TidyTools credit keys (tt_...) -> https://tools.yukai.uk/api/v1/*

    def invoke_credits(self, cls, credentials=None, response=None, error=None):
        tool = cls()
        tool.runtime = types.SimpleNamespace(credentials=credentials or {"tidytools_api_key": TT_KEY})
        if response is None and error is None:
            response = Response(200, {"success": True, "url": "https://example.com"},
                                {"x-credits-charged": "9", "x-credits-balance": "49991"})
        mock = {"side_effect": error} if error is not None else {"return_value": response}
        with patch.object(main, "_open", **mock) as opener:
            messages = list(tool._invoke({"url": "https://example.com"}))
        return messages, (opener.call_args.args[0] if opener.called else None)

    def test_credit_key_uses_bearer_and_own_host(self):
        for cls, path in ((MarkdownTool, "/api/v1/markdown"), (ContactTool, "/api/v1/contacts")):
            messages, request = self.invoke_credits(cls)
            self.assertEqual(request.full_url, "https://tools.yukai.uk" + path)
            self.assertEqual(request.get_header("Authorization"), "Bearer " + TT_KEY)
            self.assertIsNone(request.get_header("X-rapidapi-key"))
            self.assertIsNone(request.get_header("X-rapidapi-host"))
            self.assertEqual(request.get_header("X-tidytools-source"), "dify")
            self.assertTrue(messages[-1]["success"])

    def test_credit_key_wins_over_rapidapi_key(self):
        _, request = self.invoke_credits(MarkdownTool, {"tidytools_api_key": TT_KEY, "rapidapi_key": KEY})
        self.assertEqual(request.host, "tools.yukai.uk")
        self.assertIsNone(request.get_header("X-rapidapi-key"))

    def test_rapidapi_only_still_uses_rapidapi(self):
        _, request = self.invoke_credits(MarkdownTool, {"tidytools_api_key": "  ", "rapidapi_key": KEY})
        self.assertEqual(request.host, main.HOSTS["markdown"])
        self.assertIsNone(request.get_header("Authorization"))

    def test_success_adds_billing_from_headers(self):
        messages, _ = self.invoke_credits(ContactTool)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["_billing"], {"charged": 9, "balance": 49991})
        self.assertNotIn("_billing", messages[0]["data"])

    def test_rapidapi_result_has_no_billing(self):
        result, _ = self.invoke(ContactTool, {"url": "example.com"})
        self.assertNotIn("_billing", result)

    def test_target_failure_reports_zero_charge(self):
        error = HTTPError("https://tools.yukai.uk/api/v1/markdown", 422, "failure",
                          {"x-credits-charged": "0", "x-credits-balance": "50000"}, io.BytesIO(b"{}"))
        messages, _ = self.invoke_credits(MarkdownTool, error=error)
        self.assertEqual(messages[-1]["error"]["code"], "target_failed")
        self.assertEqual(messages[-1]["_billing"], {"charged": 0, "balance": 50000})

    def test_402_insufficient_credits_text_and_pricing_link(self):
        body = {"success": False, "error": {"code": "insufficient_credits", "message": "echo " + TT_KEY}}
        error = HTTPError("https://tools.yukai.uk/api/v1/markdown", 402, "Payment Required", {},
                          io.BytesIO(json.dumps(body).encode()))
        messages, _ = self.invoke_credits(MarkdownTool, error=error)
        self.assertEqual(len(messages), 2)
        self.assertIn("https://tools.yukai.uk/pricing", messages[0]["text"])
        self.assertEqual(messages[1]["status"], 402)
        self.assertEqual(messages[1]["error"]["code"], "insufficient_credits")
        self.assertIn("https://tools.yukai.uk/pricing", messages[1]["error"]["message"])
        self.assertEqual(messages[1]["rows"], [])
        self.assertNotIn(TT_KEY, json.dumps(messages))

    def test_credit_errors_name_the_credit_key(self):
        for status, code in ((401, "invalid_credential"), (403, "account_suspended"), (429, "rate_limited")):
            error = HTTPError("https://tools.yukai.uk/api/v1/contacts", status, "failure", {}, io.BytesIO(b"{}"))
            messages, _ = self.invoke_credits(ContactTool, error=error)
            self.assertEqual(messages[-1]["error"]["code"], code)
            self.assertNotIn("RapidAPI", messages[-1]["error"]["message"])

    def test_ai_extract_without_credit_route(self):
        messages, request = self.invoke_credits(AiExtractTool)
        self.assertIsNone(request)
        self.assertEqual(messages[-1]["error"]["code"], "not_available_with_credits")
        self.assertIn("RapidAPI", messages[-1]["error"]["message"])
        # With both keys, AI Web Extract keeps working through RapidAPI.
        _, request = self.invoke_credits(AiExtractTool, {"tidytools_api_key": TT_KEY, "rapidapi_key": KEY})
        self.assertEqual(request.host, main.HOSTS["ai_extract"])

    def test_credit_key_never_in_success(self):
        response = Response(200, {"success": True, "note": "echo " + TT_KEY}, {"x-credits-charged": "9"})
        messages, _ = self.invoke_credits(MarkdownTool, response=response)
        self.assertNotIn(TT_KEY, json.dumps(messages))
        self.assertEqual(messages[0]["_billing"], {"charged": 9, "balance": None})

    def test_provider_validation(self):
        provider = main.TidyToolsProvider()
        for credentials in ({}, {"rapidapi_key": "", "tidytools_api_key": "  "}, None):
            with self.assertRaises(ValueError):
                provider._validate_credentials(credentials)
        with self.assertRaises(ValueError):
            provider._validate_credentials({"tidytools_api_key": "sk-not-a-tidytools-key"})
        provider._validate_credentials({"rapidapi_key": KEY})
        provider._validate_credentials({"tidytools_api_key": TT_KEY})
        provider._validate_credentials({"tidytools_api_key": TT_KEY, "rapidapi_key": KEY})

    def test_provider_yaml_credentials_optional(self):
        provider_yaml = (ROOT / "provider" / "tidytools.yaml").read_text(encoding="utf-8")
        for name in ("apify_token:", "tidytools_api_key:", "rapidapi_key:"):
            block = provider_yaml.split(name, 1)[1].split("label:", 1)[0]
            self.assertIn("type: secret-input", block)
            self.assertIn("required: false", block)


if __name__ == "__main__":
    unittest.main()
