"""The eight tools offered only with a TidyTools API key (0.3.0); offline, no SDK, credentials or network."""

import base64
import io
import json
import re
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from test_tools import KEY, ROOT, TT_KEY, Response  # installs the Dify SDK stand-in first

import main  # noqa: E402
from tools.company_enrich import CompanyEnrichTool  # noqa: E402
from tools.domain_whois import DomainWhoisTool  # noqa: E402
from tools.email_validate import EmailValidateTool  # noqa: E402
from tools.metadata import MetadataTool  # noqa: E402
from tools.pdf import PdfTool  # noqa: E402
from tools.places_search import PlacesSearchTool  # noqa: E402
from tools.screenshot import ScreenshotTool  # noqa: E402
from tools.techstack import TechstackTool  # noqa: E402


ROUTES = json.loads((Path(ROOT).parent / "tools" / "credit-routes.json").read_text(encoding="utf-8"))

# tool class, Dify parameters, expected path, expected JSON body
CASES = [
    (ScreenshotTool, {"url": "example.com", "fullPage": True, "format": "jpeg", "width": 1440, "host": "x"},
     "/api/v1/screenshot", {"url": "example.com", "fullPage": True, "format": "jpeg", "width": 1440, "response": "json"}),
    (PdfTool, {"url": "https://example.com/report", "paper": "Letter", "landscape": False, "delayMs": None},
     "/api/v1/pdf", {"url": "https://example.com/report", "paper": "Letter", "landscape": False, "response": "json"}),
    (MetadataTool, {"url": "github.com", "render": "never"}, "/api/v1/metadata", {"url": "github.com", "render": "never"}),
    (TechstackTool, {"url": "shopify.com", "minConfidence": "high", "includeEvidence": True},
     "/api/v1/techstack", {"url": "shopify.com", "minConfidence": "high", "includeEvidence": True}),
    (EmailValidateTool, {"email": "info@python.org", "url": "ignored"}, "/api/v1/email/validate", {"email": "info@python.org"}),
    (CompanyEnrichTool, {"domain": "stripe.com", "maxPages": 2, "country": ""},
     "/api/v1/company/enrich", {"domain": "stripe.com", "maxPages": 2}),
    (PlacesSearchTool, {"location": "Berlin, DE", "category": "dentist", "limit": 3, "requireWebsite": True},
     "/api/v1/places/search", {"location": "Berlin, DE", "category": "dentist", "limit": 3, "requireWebsite": True}),
    (DomainWhoisTool, {"domain": "python.org", "checkAvailability": False},
     "/api/v1/domain/whois", {"domain": "python.org", "checkAvailability": False}),
]
NEW_TOOLS = ("screenshot", "pdf", "metadata", "techstack", "email_validate", "company_enrich", "places_search", "domain_whois")


def run(cls, params, credentials, response=None, error=None):
    tool = cls()
    tool.runtime = types.SimpleNamespace(credentials=credentials)
    if response is None and error is None:
        response = Response(200, {"success": True, "url": "https://example.com/"},
                            {"x-credits-charged": "7", "x-credits-balance": "1000"})
    mock = {"side_effect": error} if error is not None else {"return_value": response}
    with patch.object(main, "_open", **mock) as opener:
        messages = list(tool._invoke(params))
    return messages, (opener.call_args.args[0] if opener.called else None)


class CreditToolsTest(unittest.TestCase):
    def test_each_new_tool_posts_its_body_to_its_route_with_the_credit_key(self):
        self.assertEqual(len(CASES), 8)
        for cls, params, path, body in CASES:
            with self.subTest(tool=cls.__name__):
                messages, request = run(cls, params, {"tidytools_api_key": TT_KEY, "rapidapi_key": KEY})
                self.assertEqual(request.full_url, "https://tools.yukai.uk" + path)
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(json.loads(request.data), body)
                self.assertEqual(request.get_header("Authorization"), "Bearer " + TT_KEY)
                self.assertIsNone(request.get_header("X-rapidapi-key"))
                self.assertEqual(request.get_header("X-tidytools-source"), "dify")
                self.assertTrue(messages[-1]["success"])
                self.assertEqual(messages[-1]["_billing"], {"charged": 7, "balance": 1000})

    def test_company_by_name_and_missing_required_input(self):
        _, request = run(CompanyEnrichTool, {"name": "Stripe", "country": "US"}, {"tidytools_api_key": TT_KEY})
        self.assertEqual(json.loads(request.data), {"name": "Stripe", "country": "US"})
        for cls, params in ((ScreenshotTool, {"url": " "}), (EmailValidateTool, {}), (PlacesSearchTool, {"category": "cafe"}),
                            (DomainWhoisTool, {"domain": ""}), (CompanyEnrichTool, {"country": "US"})):
            with self.subTest(tool=cls.__name__):
                messages, request = run(cls, params, {"tidytools_api_key": TT_KEY})
                self.assertIsNone(request)
                self.assertEqual(messages[-1]["error"]["code"], "invalid_input")

    def test_rapidapi_key_only_has_no_new_tools(self):
        # The RapidAPI mode keeps its three tools and hosts; the new tools never reach the network with it.
        self.assertEqual(set(main.HOSTS), {"contact", "ai_extract", "markdown"})
        self.assertFalse(set(NEW_TOOLS) & set(main.HOSTS))
        for cls, params, _, _ in CASES:
            with self.subTest(tool=cls.__name__):
                messages, request = run(cls, params, {"rapidapi_key": KEY})
                self.assertIsNone(request)
                self.assertEqual(messages[-1]["error"]["code"], "credits_required")
                self.assertEqual(messages[-1]["rows"], [])
                self.assertIn("https://tools.yukai.uk/pricing", messages[0]["text"])
                self.assertNotIn(KEY, json.dumps(messages))

    def test_402_on_a_new_tool_carries_the_pricing_link(self):
        body = {"success": False, "error": {"code": "insufficient_credits", "message": "needs 60, balance 3"}}
        for cls, params, path, _ in CASES:
            with self.subTest(tool=cls.__name__):
                error = HTTPError("https://tools.yukai.uk" + path, 402, "Payment Required", {},
                                  io.BytesIO(json.dumps(body).encode()))
                messages, _ = run(cls, params, {"tidytools_api_key": TT_KEY}, error=error)
                self.assertEqual(len(messages), 2)
                self.assertIn("https://tools.yukai.uk/pricing", messages[0]["text"])
                self.assertEqual(messages[1]["status"], 402)
                self.assertEqual(messages[1]["error"]["code"], "insufficient_credits")
                self.assertIn("https://tools.yukai.uk/pricing", messages[1]["error"]["message"])

    def test_screenshot_and_pdf_become_files(self):
        png = base64.b64encode(b"\x89PNG fake").decode()
        shot = {"success": True, "url": "https://example.com/", "finalUrl": "https://www.example.com/",
                "contentType": "image/png", "bytes": 9, "image": png}
        messages, _ = run(ScreenshotTool, {"url": "example.com"}, {"tidytools_api_key": TT_KEY},
                          response=Response(200, shot, {"x-credits-charged": "9"}))
        self.assertEqual(messages[0], {"blob": b"\x89PNG fake", "meta": {"mime_type": "image/png", "filename": "www.example.com.png"}})
        self.assertNotIn("image", messages[1]["data"])
        self.assertEqual(messages[1]["rows"], [messages[1]["data"]])
        self.assertEqual(messages[1]["data"]["bytes"], 9)

        pdf = {"success": True, "url": "https://example.com/", "contentType": "application/pdf",
               "pdf": base64.b64encode(b"%PDF-1.7").decode()}
        messages, _ = run(PdfTool, {"url": "example.com"}, {"tidytools_api_key": TT_KEY}, response=Response(200, pdf))
        self.assertEqual(messages[0]["meta"], {"mime_type": "application/pdf", "filename": "example.com.pdf"})
        self.assertNotIn("pdf", messages[1]["data"])

        # A failed capture has no file; nothing charged.
        error = HTTPError("https://tools.yukai.uk/api/v1/screenshot", 422, "failure",
                          {"x-credits-charged": "0"}, io.BytesIO(b"{}"))
        messages, _ = run(ScreenshotTool, {"url": "example.com"}, {"tidytools_api_key": TT_KEY}, error=error)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["error"]["code"], "target_failed")

    def test_tools_match_the_generated_route_list(self):
        dify = {entry["tool"]: entry["path"] for entry in ROUTES["plugins"]["dify"]}
        self.assertEqual(dify, main.CREDITS_PATHS)
        routes = {route["path"]: route for route in ROUTES["routes"]}
        provider = (ROOT / "provider" / "tidytools.yaml").read_text(encoding="utf-8")
        for tool, path in dify.items():
            with self.subTest(tool=tool):
                route = routes[path]
                inputs = route["inputs"]
                # Every field the plugin may send is one the Worker handler reads.
                allowed = main.ALLOWED_PARAMS[tool] | set(main.FIXED_PARAMS.get(tool, {}))
                self.assertLessEqual(allowed, set(inputs["optional"]) | {f for group in inputs["required"] for f in group})
                spec = (ROOT / "tools" / f"{tool}.yaml").read_text(encoding="utf-8")
                self.assertIn(f"tools/{tool}.yaml", provider)
                self.assertIn(f"  name: {tool}\n", spec)
                self.assertIn(f"source: tools/{tool}.py", spec)
                self.assertTrue((ROOT / "tools" / f"{tool}.py").is_file())
                for name in re.findall(r"^  - name: (\w+)$", spec, re.M):
                    self.assertIn(name, main.ALLOWED_PARAMS[tool])

    def test_readmes_list_every_credit_tool_with_its_generated_price(self):
        routes = {route["path"]: route for route in ROUTES["routes"]}
        for readme in ("README.md", "README.對照.md"):
            text = (ROOT / readme).read_text(encoding="utf-8")
            block = text.split("<!-- credit-routes:start", 1)[1].split("<!-- credit-routes:end -->", 1)[0]
            for entry in ROUTES["plugins"]["dify"]:
                with self.subTest(readme=readme, tool=entry["tool"]):
                    route = routes[entry["path"]]
                    row = next(line for line in block.splitlines() if line.startswith(f"| {entry['title']} |"))
                    self.assertIn(f"`{entry['path']}`", row)
                    self.assertIn(str(route["perItem"] if "perItem" in route else route["credits"]), row)


if __name__ == "__main__":
    unittest.main()
