"""An unofficial Python client for the Alpha Data API. Standard library only."""

import hashlib
import hmac
import json
import random
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

__all__ = ["Alpha", "AlphaError", "company_record", "verify_webhook"]


class AlphaError(Exception):
    """status is the HTTP status, or None when there was no answer. code is Alpha's own, such as "company_not_found"."""

    def __init__(self, message, status=None, code=None, body=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body  # for rate_limit_exceeded it has calls_today, limit and sometimes resets_at
        self.retry_after = retry_after  # seconds


class Alpha:
    def __init__(self, api_key, base_url="https://api.alpha.ac/functions/v1/api-gateway/v1", timeout=60, max_retries=3):
        if not api_key:
            raise ValueError("Alpha needs an api_key")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._cache = {}  # shortcut: grows with every address asked for, add a limit if one client asks for very many

    def rating(self, ticker):
        return self._get(f"/ratings/{_segment(ticker)}")

    def rating_history(self, ticker, limit=None, since=None):
        return self._get(f"/ratings/{_segment(ticker)}/history", limit=limit, since=since)

    def ratings(self, tickers, include_dimensions=False):
        """Many companies in one request. How many depends on your tier. Look at not_found in the answer."""
        body = {"tickers": list(tickers), "include_dimensions": include_dimensions}
        return self._send("POST", "/ratings/batch", body, repeat=True)  # it only reads

    def signals(self, ticker, limit=None, since=None, tier=None, dimension=None):
        return self._get(f"/signals/{_segment(ticker)}", limit=limit, since=since, tier=tier, dimension=dimension)

    def new_signals(self, since):
        """Every signal since a checkpoint, and the checkpoint for the next time. Save it once you have handled the signals."""
        signals, cursor = [], None
        while True:
            page = self._get("/signals/feed", since=since, limit=500, cursor=cursor)
            signals += page["signals"]
            if not page.get("has_more"):
                return signals, page.get("checkpoint") or since
            if not page.get("next_cursor") or page["next_cursor"] == cursor:
                raise AlphaError("Alpha has more signals but gave no new cursor", code="no_cursor", body=page)
            cursor = page["next_cursor"]

    def attest(self, company_id, jurisdiction="EU_AI_ACT"):
        """Runs an assessment. It is only ever sent once: after a lost answer, look at attestation_history()."""
        return self._send("POST", "/attestation", {"company_id": company_id, "jurisdiction": jurisdiction})

    def attestation_history(self, company_id):
        return self._get(f"/attestation/history/{_segment(company_id)}")

    def companies(self):
        return self._get("/companies")

    def sectors(self):
        return self._get("/sectors")

    def pathways(self, ticker):
        return self._get(f"/pathways/{_segment(ticker)}")

    def insurance_risk_profile(self, ticker):
        return self._get(f"/insurance/risk-profile/{_segment(ticker)}")

    def webhooks(self):
        return self._get("/webhooks")

    def create_webhook(self, url, events, tickers=None, secret=None):
        """It is only ever sent once: after a lost answer, look at webhooks()."""
        body = {"url": url, "events": list(events), "tickers": tickers, "secret": secret}
        return self._send("POST", "/webhooks", {name: value for name, value in body.items() if value is not None})

    def delete_webhook(self, webhook_id):
        return self._send("DELETE", f"/webhooks/{_segment(webhook_id)}", repeat=True)

    def _get(self, path, **query):
        query = urlencode({name: value for name, value in query.items() if value is not None})
        path += f"?{query}" if query else ""
        etag, kept = self._cache.get(path, (None, None))
        answer, headers = self._request("GET", path, headers={"If-None-Match": etag} if etag else {}, repeat=True)
        if headers is None:  # 304: nothing has changed
            return json.loads(kept)
        if headers.get("ETag"):
            self._cache[path] = headers["ETag"], json.dumps(answer)  # as text, so changing an answer does not change the kept one
        return answer

    def _send(self, method, path, body=None, repeat=False):
        return self._request(method, path, body, repeat=repeat)[0]

    def _request(self, method, path, body=None, headers=None, repeat=False):
        for attempt in range(self._max_retries + 1):
            try:
                return _once(method, self._base_url + path, {**self._headers, **(headers or {})}, body, self._timeout)
            except AlphaError as error:
                # The limit is per day, so a 429 is only waited out when Alpha says it is short.
                wait = max(0.5 * 2**attempt * random.uniform(0.5, 1), error.retry_after or 0)
                unsure = error.status is None or error.status >= 500
                retryable = (repeat and unsure) or (error.status == 429 and error.retry_after)
                if not retryable or attempt == self._max_retries or wait > 60:
                    raise
                time.sleep(wait)


def company_record(slug, base_url="https://www.alpha.ac", timeout=60):
    """The public Registry record of a company, such as "hp-inc". Needs no key."""
    return _once("GET", f"{base_url}/api/public/companies/{_segment(slug)}", {}, None, timeout)[0]


def verify_webhook(body, signature, secret):
    """Checks a webhook and returns it as a dict. Give it the raw bytes and the X-Alpha-Signature header."""
    if not secret:
        raise ValueError("verify_webhook needs the webhook's secret")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), (signature or "").encode()):
        raise AlphaError("Not a valid Alpha webhook", code="invalid_signature")
    return json.loads(body)


def _once(method, url, headers, body, timeout):
    request = Request(url, method=method, headers={"Accept": "application/json", "User-Agent": "alpha-governance-python", **headers})
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    try:
        try:
            with urlopen(request, timeout=timeout) as response:
                status, raw, answered = response.status, response.read(), response.headers
        except HTTPError as response:
            with response:
                status, raw, answered = response.code, response.read(), response.headers
    except OSError as error:
        raise AlphaError(f"No answer from Alpha: {error}") from error
    except Exception as error:  # http.client raises its own errors when an answer breaks off
        raise AlphaError(f"The answer from Alpha broke off: {error!r}") from error
    if status == 304:
        return None, None
    try:
        answer = json.loads(raw) if raw else None
    except ValueError:
        if status < 400:
            raise AlphaError("Alpha answered with something that is not JSON", status, "not_json", raw) from None
        answer = None
    if status >= 400:
        fields = answer if isinstance(answer, dict) else {}
        code = fields.get("error") if isinstance(fields.get("error"), str) else None
        after = answered.get("Retry-After") or ""
        raise AlphaError(f"{status}: {fields.get('message') or code or 'Alpha gave no reason'}", status, code, answer, int(after) if after.isdigit() else None)
    return answer, answered


def _segment(value):
    text = str(value)
    if text in ("", ".", "..", "None"):
        raise ValueError(f"{text!r} is not usable in an address")
    return quote(text, safe="")
