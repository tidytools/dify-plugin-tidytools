"""Dify entrypoint, credential validation and fixed API transport (the buyer's Apify token, or the legacy
TidyTools credits and RapidAPI keys)."""

import base64
import binascii
import json
import re
import time
from urllib.parse import urlencode, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dify_plugin import DifyPluginEnv, Plugin, ToolProvider
from dify_plugin.errors.tool import ToolProviderCredentialValidationError


# Deliberately no user-supplied host or redirect destination for a credentialed call.
HOSTS = {
    "contact": "website-contact-extractor1.p.rapidapi.com",
    "ai_extract": "ai-web-data-extractor-api-any-page-to-structured-json.p.rapidapi.com",
    "markdown": "web-to-markdown-for-llms.p.rapidapi.com",
}
PATHS = {
    "contact": "/api/v1/contacts",
    "ai_extract": "/api/v1/ai-extract",
    "markdown": "/api/v1/markdown",
}
# TidyTools credit keys (tt_...) call our own host directly. Only routes priced in
# webcapture/worker/src/billing/prices.ts are listed (integrations/tools/credit-routes.json, which the tests
# compare with this map); /ai-extract is not sold for credits. Tools without a HOSTS entry need a credit key.
CREDITS_BASE = "https://tools.yukai.uk"
CREDITS_PATHS = {
    "contact": "/api/v1/contacts",
    "markdown": "/api/v1/markdown",
    "screenshot": "/api/v1/screenshot",
    "pdf": "/api/v1/pdf",
    "metadata": "/api/v1/metadata",
    "techstack": "/api/v1/techstack",
    "email_validate": "/api/v1/email/validate",
    "company_enrich": "/api/v1/company/enrich",
    "places_search": "/api/v1/places/search",
    "domain_whois": "/api/v1/domain/whois",
}
PRICING_URL = f"{CREDITS_BASE}/pricing"
CREDIT_KEY_RE = re.compile(r"^tt_(test|live)_[A-Za-z0-9_-]{32,64}$")
PLUGIN_VERSION = "0.4.0"

# The buyer's own Apify token runs our public Actors on the buyer's Apify account, which pays the Actors'
# published per-event prices. Host fixed, Actor ids fixed; run and dataset ids from Apify are checked before
# they go into a path. No TidyTools key is ever sent to Apify.
APIFY_API = "https://api.apify.com/v2"
APIFY_HOST = "api.apify.com"
APIFY_ACTORS = {
    "contact": "tidytools~website-contact-extractor",
    "audio_transcribe": "tidytools~audio-transcriber",
}
APIFY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,200}$")
APIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
# Subtitle file links the Actor writes into its run's key-value store (read with the same token, same host).
APIFY_RECORD_RE = re.compile(r"^https://api\.apify\.com/v2/key-value-stores/[A-Za-z0-9]{1,64}/records/[A-Za-z0-9!_.'()-]{1,256}$")
APIFY_TERMINAL = ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT")
# Wait at most this long for a run (Dify tool calls must stay under about 5 minutes; the dataset read follows).
APIFY_MAX_WAIT_SECONDS = 270
APIFY_POLL_SECONDS = 60  # Apify's waitForFinish limit
APIFY_MAX_SRT_BYTES = 2_000_000
APIFY_ERRORS = {
    400: ("invalid_input", "Apify refused the run input."),
    401: ("invalid_credential", "Check the Apify API token in the Dify TidyTools credential (Apify Console > Settings > API & Integrations)."),
    402: ("apify_payment_required", "Your Apify account cannot pay for this run (usage limit reached or no credit). Check Apify Console > Billing."),
    403: ("apify_forbidden", "This Apify token is not allowed to run the Actor. Use a token that can run Actors."),
    404: ("actor_not_found", "The TidyTools Actor was not found on Apify."),
    429: ("rate_limited", "Apify rate limit reached; retry later."),
}
ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_now = time.monotonic
PLUGIN_USER_AGENT = f"tidytools-dify/{PLUGIN_VERSION}"

# Body fields each route's Worker handler reads (credit-routes.json lists them per route).
ALLOWED_PARAMS = {
    "contact": frozenset(("url", "maxPages", "render", "includeDetails")),
    "ai_extract": frozenset(("url", "fields", "schema", "instructions", "maxChars", "maxTokens", "timeoutMs")),
    "markdown": frozenset(("url", "format", "render", "removeBoilerplate", "cssSelector", "includeLinks", "maxChars", "startIndex", "timeoutMs")),
    "screenshot": frozenset(("url", "format", "fullPage", "quality", "width", "height", "device", "darkMode", "hideCookieBanners", "delayMs", "timeoutMs")),
    "pdf": frozenset(("url", "paper", "landscape", "printBackground", "darkMode", "hideCookieBanners", "delayMs", "timeoutMs")),
    "metadata": frozenset(("url", "render", "timeoutMs")),
    "techstack": frozenset(("url", "minConfidence", "includeEvidence", "render", "timeoutMs")),
    "email_validate": frozenset(("email",)),
    "company_enrich": frozenset(("domain", "name", "country", "maxPages", "render", "includeJobs", "includeDns", "includeRdap", "includeEvidence")),
    "places_search": frozenset(("location", "category", "name", "limit", "offset", "minConfidence", "requireWebsite", "requirePhone", "requireEmail")),
    "domain_whois": frozenset(("domain", "checkAvailability")),
}
# At least one of these must be a non-empty string (checked before any request).
REQUIRED = {
    "email_validate": (("email",), "An email address is required."),
    "company_enrich": (("domain", "name"), "A company domain or a company name is required."),
    "places_search": (("location",), "A location is required, such as Berlin, DE."),
    "domain_whois": (("domain",), "A domain is required."),
}
DEFAULT_REQUIRED = (("url",), "A website URL or domain is required.")
# Screenshot and PDF ask for JSON (the routes answer raw bytes otherwise); the base64 file becomes a Dify file.
FIXED_PARAMS = {"screenshot": {"response": "json"}, "pdf": {"response": "json"}}
FILE_FIELDS = {"screenshot": "image", "pdf": "pdf"}

RAPIDAPI_ERRORS = {
    401: ("invalid_credential", "Check the RapidAPI key in the Dify credential."),
    403: ("subscription_required", "Check the RapidAPI key. Subscribe the key's RapidAPI app to this API's BASIC plan if it is not subscribed yet."),
    429: ("quota_exceeded", "RapidAPI plan quota or rate limit reached; retry later or upgrade."),
}
CREDITS_ERRORS = {
    401: ("invalid_credential", "Check the TidyTools API key in the Dify credential."),
    402: ("insufficient_credits", f"Not enough TidyTools credits for this call. Buy credits at {PRICING_URL}"),
    403: ("account_suspended", "This TidyTools account is suspended. Contact tidytools@yukai.uk."),
    404: ("not_available_with_credits", "This endpoint is not available with a TidyTools API key."),
    429: ("rate_limited", "TidyTools rate limit reached; retry later."),
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _open(request, timeout=60):
    # Never forward a key to a Location chosen by another server.
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def _redact(value, secret):
    """Keep a returned page or gateway body from echoing the credential."""
    if isinstance(value, str):
        return value.replace(secret, "[redacted]") if secret else value
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    if isinstance(value, dict):
        return {_redact(key, secret): _redact(item, secret) for key, item in value.items()}
    return value


def _failure(status, code, message):
    return {"success": False, "status": status, "error": {"code": code, "message": message}, "rows": []}


def _key(credentials, name):
    value = credentials.get(name) if isinstance(credentials, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _route(tool, credentials):
    """(mode, key) for this call, or (None, failure envelope). An Apify token wins for the tools that run an Actor;
    otherwise a credit key wins where credits are accepted."""
    apify_token = _key(credentials, "apify_token")
    credit_key = _key(credentials, "tidytools_api_key")
    rapid_key = _key(credentials, "rapidapi_key")
    if apify_token and tool in APIFY_ACTORS:
        return "apify", apify_token
    if tool not in HOSTS and tool not in CREDITS_PATHS:
        return None, _failure(0, "missing_credential",
                              "This tool needs an Apify API token in the Dify TidyTools credential "
                              "(free Apify account: https://console.apify.com/sign-up).")
    if credit_key and tool in CREDITS_PATHS:
        return "credits", credit_key
    if rapid_key and tool in HOSTS:
        return "rapidapi", rapid_key
    if apify_token:
        return None, _failure(0, "not_available_with_apify",
                              "This tool does not run with an Apify token; it needs a legacy TidyTools API key or "
                              "RapidAPI key. With an Apify token, use Website Contacts or Audio Transcribe.")
    if tool not in HOSTS:
        return None, _failure(0, "credits_required",
                              f"This tool needs a TidyTools API key (tt_...). Buy credits at {PRICING_URL}")
    if credit_key:
        return None, _failure(0, "not_available_with_credits",
                              "This tool is not available with a TidyTools API key; add a RapidAPI key to use it.")
    return None, _failure(0, "missing_credential",
                          "Add an Apify API token (or a legacy TidyTools API key or RapidAPI key) in the Dify TidyTools credential.")


def _billing(headers):
    """Credits charged and balance left, from the Worker's x-credits-* headers (None when absent)."""
    def number(name):
        value = headers.get(name) if headers is not None else None
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    charged, balance = number("x-credits-charged"), number("x-credits-balance")
    return None if charged is None and balance is None else {"charged": charged, "balance": balance}


def _int_param(params, name, low, high):
    """An optional whole-number Dify parameter (Dify numbers may arrive as 5.0 or "5"); None when unset or invalid."""
    value = params.get(name)
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or not low <= number <= high:
        return None
    return int(number)


def _text_param(params, name, limit=2000):
    value = params.get(name)
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _apify_input(tool, params):
    """(Actor input, None) with only fields the Actor's input schema defines, or (None, failure envelope)."""
    url = _text_param(params, "url")
    if tool == "contact":
        if not url:
            return None, _failure(0, "invalid_input", DEFAULT_REQUIRED[1])
        actor_input = {"domains": [url]}
        pages = _int_param(params, "maxPages", 1, 8)
        if pages is not None:
            actor_input["maxPagesPerSite"] = pages
        return actor_input, None
    if not url:
        return None, _failure(0, "invalid_input", "An audio or video URL is required.")
    actor_input = {"urls": [url]}
    language = _text_param(params, "language", 40)
    if language:
        actor_input["language"] = language
    minutes = _int_param(params, "maxMinutesPerFile", 1, 100000)
    if minutes is not None:
        actor_input["maxMinutesPerFile"] = minutes
    return actor_input, None


def _apify_request(method, path, token, query=None, body=None, timeout=60):
    """(HTTP status, parsed JSON or None) of one call to the fixed Apify host. Raises OSError family on network
    failure and ValueError on an unreadable success body."""
    url = f"{APIFY_API}{path}" + (f"?{urlencode(query)}" if query else "")
    headers = {"Authorization": f"Bearer {token}", "User-Agent": PLUGIN_USER_AGENT, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with _open(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        try:
            payload = json.loads(error.read() or b"null")
        except (ValueError, UnicodeError, OSError):
            payload = None
        finally:
            error.close()
        return error.code, payload


def _apify_error(status, payload, token, run=None):
    code, message = APIFY_ERRORS.get(status, ("api_error", f"Apify returned HTTP {status}."))
    detail = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("message"), str) and status != 401:
        message = f"{message} Apify: {detail['message'][:300]}"
    result = _failure(status, code, _redact(message, token))
    if run is not None:
        result["run"] = run
    return result


def _run_info(run):
    run_id = run.get("id")
    dataset_id = run.get("defaultDatasetId")
    return {
        "id": run_id,
        "status": run.get("status"),
        "datasetId": dataset_id,
        "consoleUrl": f"https://console.apify.com/view/runs/{run_id}",
    }


def _charged_events(run):
    counts = run.get("chargedEventCounts")
    if not isinstance(counts, dict):
        return {}
    return {str(name): value for name, value in counts.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)}


def _fetch_srt(url, token):
    """Subtitle text from the run's key-value store on the fixed Apify host; None when it cannot be read."""
    if not isinstance(url, str) or not APIFY_RECORD_RE.match(url):
        return None
    request = Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": PLUGIN_USER_AGENT}, method="GET")
    try:
        with _open(request, timeout=60) as response:
            if response.status != 200:
                return None
            raw = response.read(APIFY_MAX_SRT_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
    if len(raw) > APIFY_MAX_SRT_BYTES:
        return None
    return raw.decode("utf-8", "replace")


def call_apify(tool, params, token):
    """Run one TidyTools Actor on the buyer's Apify account: start, wait (at most APIFY_MAX_WAIT_SECONDS), read
    the dataset. The buyer's account pays the Actor's per-event prices; nothing else is charged."""
    actor_input, failure = _apify_input(tool, params)
    if failure is not None:
        return failure
    deadline = _now() + APIFY_MAX_WAIT_SECONDS

    def wait():
        return max(0, min(APIFY_POLL_SECONDS, int(deadline - _now())))

    try:
        seconds = wait()
        status, payload = _apify_request("POST", f"/acts/{APIFY_ACTORS[tool]}/runs", token,
                                         query={"waitForFinish": seconds}, body=actor_input, timeout=seconds + 30)
    except (URLError, TimeoutError, OSError):
        return _failure(0, "network_error", "Apify could not be reached; retry later. If a run did start, it is "
                                            "listed in Apify Console > Runs: https://console.apify.com/actors/runs")
    except (ValueError, UnicodeError):
        return _failure(0, "invalid_response", "Apify returned an unreadable response.")
    if not 200 <= status < 300:
        return _apify_error(status, payload, token)
    run = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(run, dict) or not APIFY_ID_RE.match(str(run.get("id", ""))) \
            or not APIFY_ID_RE.match(str(run.get("defaultDatasetId", ""))):
        return _failure(status, "invalid_response", "Apify did not return a run.")
    run = _redact(run, token)

    while run.get("status") not in APIFY_TERMINAL and wait() > 0:
        try:
            seconds = wait()
            status, payload = _apify_request("GET", f"/actor-runs/{run['id']}", token,
                                             query={"waitForFinish": seconds}, timeout=seconds + 30)
        except (URLError, TimeoutError, OSError, ValueError, UnicodeError):
            break  # reported below as a run still in progress, with its link
        if not 200 <= status < 300:
            return _apify_error(status, payload, token, _run_info(run))
        polled = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(polled, dict) and polled.get("id") == run["id"]:
            run = {**run, **_redact(polled, token)}

    info = _run_info(run)
    billing = {"paidBy": "apify", "chargedEventCounts": _charged_events(run)}
    if run.get("status") not in APIFY_TERMINAL:
        result = _failure(0, "run_timeout",
                          f"The Apify run is still {run.get('status') or 'running'} after {APIFY_MAX_WAIT_SECONDS} seconds. "
                          f"It goes on in your Apify account and is charged there as usual; its result will be in "
                          f"dataset {info['datasetId']}: {info['consoleUrl']}")
        result.update({"run": info, "_billing": billing})
        return result
    if run.get("status") != "SUCCEEDED":
        message = run.get("statusMessage") if isinstance(run.get("statusMessage"), str) else ""
        result = _failure(0, "run_failed", f"The Apify run ended with status {run.get('status')}. "
                                           f"{message[:300]} {info['consoleUrl']}".replace("  ", " "))
        result.update({"run": info, "_billing": billing})
        return result

    try:
        status, items = _apify_request("GET", f"/datasets/{run['defaultDatasetId']}/items", token,
                                       query={"clean": "true", "format": "json", "limit": 100})
    except (URLError, TimeoutError, OSError, ValueError, UnicodeError):
        status, items = 0, None
    if not 200 <= status < 300 or not isinstance(items, list):
        result = _failure(status, "dataset_unreadable",
                          f"The Apify run succeeded but its dataset could not be read; open {info['consoleUrl']}")
        result.update({"run": info, "_billing": billing})
        return result
    rows = [row for row in _redact(items, token) if isinstance(row, dict)]
    first = rows[0] if rows else None
    if first is None:
        result = _failure(200, "no_results", f"The Apify run returned no rows; open {info['consoleUrl']}")
    elif first.get("success") is False:
        code = first.get("errorType") if isinstance(first.get("errorType"), str) and ERROR_CODE_RE.match(first["errorType"]) else "target_failed"
        message = first.get("error") if isinstance(first.get("error"), str) else "The Actor could not process this input (not charged)."
        result = _failure(200, code, message[:500])
        result["data"] = first
    else:
        result = {"success": True, "status": 200, "data": first, "rows": rows}
        if tool == "audio_transcribe":
            result["text"] = first.get("text") if isinstance(first.get("text"), str) else ""
            srt = _fetch_srt(first.get("srtUrl"), token)
            if srt is not None:
                result["srt"] = _redact(srt, token)
    result.update({"run": info, "_billing": billing})
    return result


def call_api(tool, params, credentials):
    """Call one known API; return a stable JSON envelope and never expose the key."""
    if tool not in HOSTS and tool not in CREDITS_PATHS and tool not in APIFY_ACTORS:
        raise ValueError("Unknown TidyTools tool")
    mode, key = _route(tool, credentials)
    if mode is None:
        return key
    if not isinstance(params, dict):
        return _failure(0, "invalid_input", "Tool parameters must be an object.")
    if mode == "apify":
        return call_apify(tool, params, key)
    body = {name: value for name, value in params.items() if name in ALLOWED_PARAMS[tool] and value is not None and value != ""}
    required, message = REQUIRED.get(tool, DEFAULT_REQUIRED)
    if not any(isinstance(body.get(name), str) and body[name].strip() for name in required):
        return _failure(0, "invalid_input", message)
    body.update(FIXED_PARAMS.get(tool, {}))
    headers = {"Content-Type": "application/json", "User-Agent": PLUGIN_USER_AGENT, "X-TidyTools-Source": "dify"}
    if mode == "credits":
        url = f"{CREDITS_BASE}{CREDITS_PATHS[tool]}"
        headers["Authorization"] = f"Bearer {key}"
        service, errors = "The TidyTools API", CREDITS_ERRORS
    else:
        host = HOSTS[tool]
        url = f"https://{host}{PATHS[tool]}"
        headers.update({"X-RapidAPI-Key": key, "X-RapidAPI-Host": host})
        service, errors = "RapidAPI", RAPIDAPI_ERRORS
    request = Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    billing = None
    try:
        with _open(request) as response:
            status = response.status
            if mode == "credits":
                billing = _billing(getattr(response, "headers", None))
            payload = json.load(response)
    except HTTPError as error:
        status = error.code
        if mode == "credits":
            billing = _billing(error.headers)
        error.close()
        payload = None
    except (URLError, TimeoutError, OSError):
        return _failure(0, "network_error", f"{service} could not be reached; retry later.")
    except (ValueError, UnicodeError):
        return _failure(0, "invalid_response", f"{service} returned an unreadable response.")

    if status in errors:
        result = _failure(status, *errors[status])
    elif status == 422:
        result = _failure(status, "target_failed", "The target website could not be read or was blocked.")
    elif not 200 <= status < 300:
        result = _failure(status, "api_error", f"{service} returned HTTP {status}.")
    elif not isinstance(payload, dict) or payload.get("success") is False:
        result = _failure(status, "api_error", "The API did not return a successful result.")
    else:
        data = _redact(payload, key)
        result = {"success": True, "status": status, "data": data, "rows": [data]}
    if billing is not None:
        result["_billing"] = billing
    return result


def _take_file(name, result):
    """(bytes, meta) of a screenshot or PDF answer, removed from the envelope's data; None when there is none."""
    field = FILE_FIELDS.get(name)
    data = result.get("data") if result.get("success") else None
    if not field or not isinstance(data, dict) or not isinstance(data.get(field), str):
        return None
    try:
        blob = base64.b64decode(data[field], validate=True)
    except (binascii.Error, ValueError):
        return None
    data = {key: value for key, value in data.items() if key != field}
    result["data"], result["rows"] = data, [data]
    mime = data.get("contentType") if isinstance(data.get("contentType"), str) else "application/octet-stream"
    host = urlparse(str(data.get("finalUrl") or data.get("url") or "")).hostname or "page"
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}.get(mime, "bin")
    return blob, {"mime_type": mime, "filename": f"{host}.{extension}"}


def tool_messages(tool, name, params):
    """Messages for one tool run: a file (screenshot, PDF), then the JSON envelope, preceded by a plain-text
    note when credits ran out, a run is still going or no Apify token is set, or by the transcript text."""
    result = call_api(name, params, tool.runtime.credentials)
    if result.get("error", {}).get("code") in ("insufficient_credits", "credits_required", "run_timeout") \
            or (name in APIFY_ACTORS and name not in HOSTS and result.get("error", {}).get("code") == "missing_credential"):
        yield tool.create_text_message(result["error"]["message"])
    elif result.get("success") and isinstance(result.get("text"), str) and result["text"]:
        yield tool.create_text_message(result["text"])
    file = _take_file(name, result)
    if file is not None:
        yield tool.create_blob_message(file[0], meta=file[1])
    yield tool.create_json_message(result)


class TidyToolsProvider(ToolProvider):
    def _validate_credentials(self, credentials):
        apify_token = _key(credentials, "apify_token")
        credit_key = _key(credentials, "tidytools_api_key")
        if not apify_token and not credit_key and not _key(credentials, "rapidapi_key"):
            raise ToolProviderCredentialValidationError(
                "Enter an Apify API token (or a legacy TidyTools API key or RapidAPI key).")
        if apify_token and (apify_token.startswith("tt_") or not APIFY_TOKEN_RE.match(apify_token)):
            raise ToolProviderCredentialValidationError(
                "An Apify API token looks like apify_api_... (Apify Console > Settings > API & Integrations).")
        if credit_key and not CREDIT_KEY_RE.match(credit_key):
            raise ToolProviderCredentialValidationError("A TidyTools API key looks like tt_live_... or tt_test_...")
        # Credential checks are local (no network call, nothing charged); a wrong token shows as
        # invalid_credential on the first tool run.


if __name__ == "__main__":
    Plugin(DifyPluginEnv()).run()
