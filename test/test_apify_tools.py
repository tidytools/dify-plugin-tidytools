"""The buyer's Apify token path (0.4.0): Audio Transcribe and Website Contacts run TidyTools Actors on the
buyer's Apify account. Offline: no SDK, credentials or network."""

import io
import json
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from test_tools import KEY, ROOT, TT_KEY, Response  # installs the Dify SDK stand-in first

import main  # noqa: E402
from tools.audio_transcribe import AudioTranscribeTool  # noqa: E402
from tools.contact import ContactTool  # noqa: E402
from tools.markdown import MarkdownTool  # noqa: E402


TOKEN = "apify_api_" + "Z" * 36
AUDIO_URL = "https://example.com/talk.mp3"
SRT_URL = "https://api.apify.com/v2/key-value-stores/KVS1/records/talk.srt"
SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello world\n"
TRANSCRIPT_ROW = {"success": True, "charged": True, "url": AUDIO_URL, "text": "Hello world", "billedMinutes": 1,
                  "language": "en", "segments": [{"start": 0, "end": 2, "text": "Hello world"}], "srtUrl": SRT_URL}


class Raw(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status = status
        self.headers = {}


def run_data(status, **extra):
    return {"data": {"id": "RUN1", "status": status, "defaultDatasetId": "DS1", **extra}}


class FakeApify:
    """Answers the three Apify calls by URL; records every request."""

    def __init__(self, start=None, polls=(), items=None, srt=SRT, dataset_status=200):
        self.start = start if start is not None else run_data("RUNNING")
        self.polls = list(polls) or [run_data("SUCCEEDED", chargedEventCounts={"audio-minute": 1})]
        self.items = items if items is not None else [TRANSCRIPT_ROW]
        self.srt = srt
        self.dataset_status = dataset_status
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout=60):
        self.requests.append(request)
        self.timeouts.append(timeout)
        path = urlparse(request.full_url).path
        if request.get_method() == "POST" and path.endswith("/runs"):
            if isinstance(self.start, Exception):
                raise self.start
            return Response(201, self.start)
        if path.startswith("/v2/actor-runs/"):
            answer = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            if isinstance(answer, Exception):
                raise answer
            return Response(200, answer)
        if path.startswith("/v2/datasets/"):
            return Response(self.dataset_status, self.items)
        if path.startswith("/v2/key-value-stores/"):
            return Raw(200, self.srt.encode("utf-8"))
        raise AssertionError(f"unexpected request {request.full_url}")


def invoke(cls, params, credentials=None, fake=None):
    tool = cls()
    tool.runtime = types.SimpleNamespace(credentials=credentials if credentials is not None else {"apify_token": TOKEN})
    fake = fake or FakeApify()
    with patch.object(main, "_open", side_effect=fake):
        messages = list(tool._invoke(params))
    return messages, fake


def http_error(status, body):
    return HTTPError("https://api.apify.com/v2/acts/x/runs", status, "failure", {}, io.BytesIO(json.dumps(body).encode()))


class ApifyToolsTest(unittest.TestCase):
    def test_no_token_clear_message_and_no_request(self):
        for credentials in ({}, {"apify_token": "   "}, {"tidytools_api_key": TT_KEY, "rapidapi_key": KEY}):
            with patch.object(main, "_open") as opener:
                tool = AudioTranscribeTool()
                tool.runtime = types.SimpleNamespace(credentials=credentials)
                messages = list(tool._invoke({"url": AUDIO_URL}))
            opener.assert_not_called()
            self.assertEqual(messages[-1]["error"]["code"], "missing_credential")
            self.assertIn("Apify API token", messages[0]["text"])
            self.assertEqual(messages[-1]["rows"], [])

    def test_audio_success_start_poll_dataset(self):
        messages, fake = invoke(AudioTranscribeTool, {"url": AUDIO_URL, "language": "en", "maxMinutesPerFile": 5.0,
                                                      "host": "attacker.example", "speakerLabels": True})
        start, poll, dataset, srt = fake.requests
        self.assertEqual(start.get_method(), "POST")
        self.assertEqual(start.full_url.split("?")[0], "https://api.apify.com/v2/acts/tidytools~audio-transcriber/runs")
        self.assertEqual(parse_qs(urlparse(start.full_url).query), {"waitForFinish": ["60"]})
        # Only fields of the Actor's input schema; unknown tool parameters are not forwarded.
        self.assertEqual(json.loads(start.data), {"urls": [AUDIO_URL], "language": "en", "maxMinutesPerFile": 5})
        self.assertEqual(start.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertEqual(poll.full_url.split("?")[0], "https://api.apify.com/v2/actor-runs/RUN1")
        self.assertEqual(dataset.full_url.split("?")[0], "https://api.apify.com/v2/datasets/DS1/items")
        self.assertEqual(srt.full_url, SRT_URL)
        for request in fake.requests:
            self.assertEqual(urlparse(request.full_url).hostname, "api.apify.com")
            self.assertIsNone(request.get_header("X-rapidapi-key"))
            self.assertNotIn(TOKEN, request.full_url)
        self.assertTrue(all(timeout <= 90 for timeout in fake.timeouts))
        text, result = messages
        self.assertEqual(text["text"], "Hello world")
        self.assertTrue(result["success"])
        self.assertEqual(result["text"], "Hello world")
        self.assertEqual(result["srt"], SRT)
        self.assertEqual(result["data"]["billedMinutes"], 1)
        self.assertEqual(result["rows"], [TRANSCRIPT_ROW])
        self.assertEqual(result["_billing"], {"paidBy": "apify", "chargedEventCounts": {"audio-minute": 1}})
        self.assertEqual(result["run"], {"id": "RUN1", "status": "SUCCEEDED", "datasetId": "DS1",
                                         "consoleUrl": "https://console.apify.com/view/runs/RUN1"})

    def test_run_failed(self):
        fake = FakeApify(polls=[run_data("FAILED", statusMessage="Out of memory")])
        messages, fake = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
        result = messages[-1]
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "run_failed")
        self.assertIn("FAILED", result["error"]["message"])
        self.assertIn("https://console.apify.com/view/runs/RUN1", result["error"]["message"])
        self.assertEqual(result["rows"], [])
        self.assertEqual(len(fake.requests), 2)  # no dataset read

    def test_run_timeout_returns_run_link(self):
        clock = iter(range(0, 10_000, 61))
        fake = FakeApify(polls=[run_data("RUNNING")])
        with patch.object(main, "_now", side_effect=lambda: next(clock)):
            messages, fake = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
        result = messages[-1]
        self.assertEqual(result["error"]["code"], "run_timeout")
        self.assertIn("https://console.apify.com/view/runs/RUN1", result["error"]["message"])
        self.assertIn("DS1", result["error"]["message"])
        self.assertEqual(result["run"]["status"], "RUNNING")
        self.assertEqual(messages[0]["text"], result["error"]["message"])
        self.assertFalse(any("/datasets/" in request.full_url for request in fake.requests))
        self.assertLessEqual(len(fake.requests), 1 + main.APIFY_MAX_WAIT_SECONDS // 60 + 1)

    def test_poll_network_error_is_reported_with_link(self):
        fake = FakeApify(polls=[URLError("down")])
        messages, _ = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
        self.assertEqual(messages[-1]["error"]["code"], "run_timeout")
        self.assertIn("console.apify.com/view/runs/RUN1", messages[-1]["error"]["message"])

    def test_401_invalid_token(self):
        fake = FakeApify(start=http_error(401, {"error": {"type": "token-not-valid", "message": "Bad " + TOKEN}}))
        messages, fake = invoke(ContactTool, {"url": "example.com"}, fake=fake)
        result = messages[-1]
        self.assertEqual(result["status"], 401)
        self.assertEqual(result["error"]["code"], "invalid_credential")
        self.assertIn("Apify API token", result["error"]["message"])
        self.assertEqual(len(fake.requests), 1)
        self.assertNotIn(TOKEN, json.dumps(messages))

    def test_402_and_400_keep_apify_reason(self):
        for status, code in ((402, "apify_payment_required"), (400, "invalid_input")):
            fake = FakeApify(start=http_error(status, {"error": {"message": "reason " + TOKEN}}))
            messages, _ = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
            self.assertEqual(messages[-1]["error"]["code"], code)
            self.assertIn("reason [redacted]", messages[-1]["error"]["message"])
            self.assertNotIn(TOKEN, json.dumps(messages))

    def test_token_never_in_output(self):
        echo = dict(TRANSCRIPT_ROW, text="said " + TOKEN, note=[TOKEN])
        fake = FakeApify(polls=[run_data("SUCCEEDED", statusMessage=TOKEN)], items=[echo], srt=SRT + TOKEN)
        messages, _ = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
        self.assertNotIn(TOKEN, json.dumps(messages))
        self.assertIn("[redacted]", messages[-1]["srt"])

    def test_redirects_refused_and_srt_host_fixed(self):
        handlers = []
        with patch.object(main, "build_opener", side_effect=lambda *h: handlers.extend(h) or types.SimpleNamespace(open=lambda r, timeout: None)):
            main._open(object(), timeout=5)
        self.assertTrue(any(isinstance(h, main._NoRedirect) for h in handlers))
        for url in ("https://attacker.example/v2/key-value-stores/KVS1/records/a.srt",
                    "http://api.apify.com/v2/key-value-stores/KVS1/records/a.srt",
                    "https://api.apify.com.attacker.example/v2/key-value-stores/KVS1/records/a.srt",
                    "https://api.apify.com/v2/users/me"):
            fake = FakeApify(items=[dict(TRANSCRIPT_ROW, srtUrl=url)])
            messages, fake = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
            self.assertTrue(messages[-1]["success"])
            self.assertNotIn("srt", messages[-1])
            self.assertEqual(len(fake.requests), 3)

    def test_unexpected_run_ids_are_not_used_in_paths(self):
        fake = FakeApify(start={"data": {"id": "../users/me", "status": "RUNNING", "defaultDatasetId": "DS1"}})
        messages, fake = invoke(AudioTranscribeTool, {"url": AUDIO_URL}, fake=fake)
        self.assertEqual(messages[-1]["error"]["code"], "invalid_response")
        self.assertEqual(len(fake.requests), 1)

    def test_contact_prefers_apify_token(self):
        row = {"success": True, "charged": True, "domain": "example.com", "primaryEmail": "hello@example.com"}
        fake = FakeApify(polls=[run_data("SUCCEEDED", chargedEventCounts={"site-processed": 1})], items=[row])
        messages, fake = invoke(ContactTool, {"url": "example.com", "maxPages": 2, "render": "never"},
                                {"apify_token": TOKEN, "tidytools_api_key": TT_KEY, "rapidapi_key": KEY}, fake)
        start = fake.requests[0]
        self.assertEqual(start.full_url.split("?")[0], "https://api.apify.com/v2/acts/tidytools~website-contact-extractor/runs")
        self.assertEqual(json.loads(start.data), {"domains": ["example.com"], "maxPagesPerSite": 2})
        self.assertEqual(len(messages), 1)  # no transcript text message for contacts
        self.assertEqual(messages[0]["data"]["primaryEmail"], "hello@example.com")
        self.assertEqual(messages[0]["_billing"]["chargedEventCounts"], {"site-processed": 1})
        self.assertNotIn(TT_KEY, json.dumps([r.headers for r in fake.requests]))

    def test_free_failure_row(self):
        row = {"success": False, "charged": False, "errorType": "blocked", "error": "The site refused (not charged)."}
        fake = FakeApify(polls=[run_data("SUCCEEDED", chargedEventCounts={})], items=[row])
        messages, _ = invoke(ContactTool, {"url": "example.com"}, fake=fake)
        result = messages[-1]
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], {"code": "blocked", "message": "The site refused (not charged)."})
        self.assertEqual(result["data"], row)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["_billing"]["chargedEventCounts"], {})

    def test_missing_url_no_request(self):
        for cls in (AudioTranscribeTool, ContactTool):
            with patch.object(main, "_open") as opener:
                tool = cls()
                tool.runtime = types.SimpleNamespace(credentials={"apify_token": TOKEN})
                messages = list(tool._invoke({"url": "  "}))
            opener.assert_not_called()
            self.assertEqual(messages[-1]["error"]["code"], "invalid_input")

    def test_apify_only_tool_without_actor(self):
        with patch.object(main, "_open") as opener:
            tool = MarkdownTool()
            tool.runtime = types.SimpleNamespace(credentials={"apify_token": TOKEN})
            messages = list(tool._invoke({"url": "example.com"}))
        opener.assert_not_called()
        self.assertEqual(messages[-1]["error"]["code"], "not_available_with_apify")
        # A legacy key next to the token keeps the other tools on their old route.
        _, request = None, None
        with patch.object(main, "_open", return_value=Response(200, {"success": True})) as opener:
            main.call_api("markdown", {"url": "example.com"}, {"apify_token": TOKEN, "tidytools_api_key": TT_KEY})
        self.assertEqual(opener.call_args.args[0].host, "tools.yukai.uk")

    def test_provider_validation(self):
        provider = main.TidyToolsProvider()
        provider._validate_credentials({"apify_token": TOKEN})
        provider._validate_credentials({"apify_token": TOKEN, "rapidapi_key": KEY})
        for bad in ({"apify_token": TT_KEY}, {"apify_token": "short"}, {"apify_token": "has space " + "x" * 30}):
            with self.assertRaises(ValueError):
                provider._validate_credentials(bad)

    def test_manifest_lists_audio_tool(self):
        provider = (ROOT / "provider" / "tidytools.yaml").read_text(encoding="utf-8")
        self.assertIn("tools/audio_transcribe.yaml", provider)
        self.assertLess(provider.index("apify_token:"), provider.index("tidytools_api_key:"))
        spec = (ROOT / "tools" / "audio_transcribe.yaml").read_text(encoding="utf-8")
        self.assertIn("source: tools/audio_transcribe.py", spec)
        self.assertIn("version: 0.4.0", (ROOT / "manifest.yaml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
