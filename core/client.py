"""Proxy-free local client for core.bridge; never automatically retries jobs."""
from __future__ import annotations

import http.client
import json
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from .bridge import (
    DEFAULT_CLAIM_TIMEOUT,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_MAX_LEASE,
    DEFAULT_PORTS,
    MAX_BODY,
    MAX_LONG_LEASE,
    MAX_RESPONSE,
    MAX_TIMEOUT,
    MIN_LEASE_SECONDS,
    ValidationError,
    error,
    load_token,
    number,
    strict_loads,
    text,
    validate_operation,
)


class BridgeClient:
    def __init__(self, app, port=None, *, token_paths=None, env_var=None, validate_fn=None):
        if app not in DEFAULT_PORTS:
            raise ValidationError(f"app must be one of: {', '.join(DEFAULT_PORTS)}.")
        self.app = app
        self.port = DEFAULT_PORTS[app] if port is None else port
        number(self.port, "port", 1, 65535, integer=True)
        self.token_paths = token_paths
        self.env_var = env_var
        self.validate_fn = validate_fn
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.opener = build_opener(ProxyHandler({}))

    def _request(self, endpoint, payload=None, timeout=5):
        try:
            if self.token_paths is None and self.env_var is None:
                token = load_token(self.app)
            else:
                token = load_token(self.app, token_paths=self.token_paths, env_var=self.env_var)
        except (OSError, ValidationError):
            return error("disconnected", "Bridge token is missing or invalid. Start the app bridge and open its MCP panel.", outcome_unknown=False)
        raw = None if payload is None else json.dumps(payload, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if raw is not None and len(raw) > MAX_BODY:
            return error("validation_error", f"Request exceeds the {MAX_BODY}-byte limit.", outcome_unknown=False)
        headers = {"Authorization": "Bearer " + token}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + endpoint, data=raw, headers=headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise ValueError("Bridge response exceeds the size limit.")
                # Health adds wrapper fields around one valid /result receipt.
                result = strict_loads(body.decode("utf-8"), max_depth=36, max_values=20100)
                if not isinstance(result, dict):
                    raise ValueError("Bridge response must be a JSON object.")
                json.dumps(result, allow_nan=False)
                return result
        except HTTPError as exc:
            try:
                try:
                    body = exc.read(MAX_BODY + 1)
                    if len(body) <= MAX_BODY:
                        result = strict_loads(body.decode("utf-8"))
                        if isinstance(result, dict):
                            json.dumps(result, allow_nan=False)
                            return result
                except (ValueError, UnicodeError, RecursionError, OSError, TimeoutError, http.client.HTTPException):
                    pass
            finally:
                exc.close()
            return error("http_error", f"Bridge returned HTTP {exc.code}; inspect the bridge and panel connection.", outcome_unknown=payload is not None)
        except (socket.timeout, TimeoutError):
            return error("timeout", "Bridge response timed out. A submitted operation may have executed; do not retry automatically.", outcome_unknown=payload is not None)
        except ConnectionRefusedError:
            return error("disconnected", "Cannot reach the bridge. Start the bridge and open the Adobe MCP panel.", outcome_unknown=False)
        except URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                return error("disconnected", "Cannot reach the bridge. Start the bridge and open the Adobe MCP panel.", outcome_unknown=False)
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                return error("timeout", "Bridge response timed out. A submitted operation may have executed; do not retry automatically.", outcome_unknown=payload is not None)
            return error("disconnected", "Cannot reach the bridge. Start the bridge and open the Adobe MCP panel. A submitted call must not be retried until its outcome is checked.", outcome_unknown=payload is not None)
        except OSError:
            return error("disconnected", "Cannot reach the bridge. Start the bridge and open the Adobe MCP panel. A submitted call must not be retried until its outcome is checked.", outcome_unknown=payload is not None)
        except (http.client.HTTPException, ValueError, UnicodeError, RecursionError):
            return error("invalid_response", "Bridge returned invalid or incomplete HTTP/JSON data. Check the app before retrying any submitted operation.", outcome_unknown=payload is not None)

    def health(self):
        return self._request("/health")

    def clear_unknown(self, job_id=None):
        if job_id is not None:
            try:
                job_id = text(job_id, "job_id")
            except ValidationError as exc:
                return error("validation_error", str(exc), outcome_unknown=False)
        return self._request("/clear-unknown", {"job_id": job_id} if job_id is not None else {}, timeout=5)

    def call(self, operation, args, timeout=30):
        try:
            args = self.validate_fn(operation, args) if self.validate_fn else validate_operation(self.app, operation, args)
            number(timeout, "timeout", 0.01, MAX_TIMEOUT)
        except (ValueError, OverflowError) as exc:
            return error("validation_error", str(exc), outcome_unknown=False)
        return self._request("/call", {"operation": operation, "args": args, "timeout": timeout}, timeout=timeout + 5)

    def submit(
        self,
        operation,
        args,
        *,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        max_lease=DEFAULT_MAX_LEASE,
        claim_timeout=DEFAULT_CLAIM_TIMEOUT,
    ):
        try:
            args = self.validate_fn(operation, args) if self.validate_fn else validate_operation(self.app, operation, args)
            lease_seconds = float(number(lease_seconds, "lease_seconds", MIN_LEASE_SECONDS, MAX_TIMEOUT))
            max_lease = float(number(max_lease, "max_lease", lease_seconds, MAX_LONG_LEASE))
            claim_timeout = float(number(claim_timeout, "claim_timeout", MIN_LEASE_SECONDS, MAX_TIMEOUT))
        except (ValueError, OverflowError) as exc:
            return error("validation_error", str(exc), outcome_unknown=False)
        return self._request(
            "/submit",
            {
                "operation": operation,
                "args": args,
                "lease_seconds": lease_seconds,
                "max_lease": max_lease,
                "claim_timeout": claim_timeout,
            },
            timeout=10,
        )

    def status(self, job_id=None):
        if job_id is not None:
            try:
                job_id = text(job_id, "job_id")
            except ValidationError as exc:
                return error("validation_error", str(exc), outcome_unknown=False)
            return self._request(f"/status?job_id={quote(job_id, safe='')}", timeout=5)
        return self._request("/status", timeout=5)

    def heartbeat(self, job_id, *, extend_seconds=None):
        try:
            job_id = text(job_id, "id")
            if extend_seconds is not None:
                extend_seconds = float(number(extend_seconds, "extend_seconds", MIN_LEASE_SECONDS, MAX_TIMEOUT))
        except (ValueError, OverflowError) as exc:
            return error("validation_error", str(exc), outcome_unknown=False)
        payload = {"id": job_id}
        if extend_seconds is not None:
            payload["extend_seconds"] = extend_seconds
        return self._request("/heartbeat", payload, timeout=5)

    def call_long(
        self,
        operation,
        args,
        *,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        max_lease=DEFAULT_MAX_LEASE,
        claim_timeout=DEFAULT_CLAIM_TIMEOUT,
        poll_interval=1.0,
        max_wait_seconds=None,
    ):
        try:
            args = self.validate_fn(operation, args) if self.validate_fn else validate_operation(self.app, operation, args)
            lease_seconds = float(number(lease_seconds, "lease_seconds", MIN_LEASE_SECONDS, MAX_TIMEOUT))
            max_lease = float(number(max_lease, "max_lease", lease_seconds, MAX_LONG_LEASE))
            claim_timeout = float(number(claim_timeout, "claim_timeout", MIN_LEASE_SECONDS, MAX_TIMEOUT))
            poll_interval = float(number(poll_interval, "poll_interval", 0.01, 30.0))
            if max_wait_seconds is not None:
                max_wait_seconds = float(number(max_wait_seconds, "max_wait_seconds", 0.05, MAX_LONG_LEASE))
        except (ValueError, OverflowError) as exc:
            return error("validation_error", str(exc), outcome_unknown=False)

        submitted = self.submit(
            operation,
            args,
            lease_seconds=lease_seconds,
            max_lease=max_lease,
            claim_timeout=claim_timeout,
        )
        if not isinstance(submitted, dict) or submitted.get("success") is not True:
            return submitted
        job_id = submitted.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return error("invalid_response", "Bridge /submit response did not include a job_id.", outcome_unknown=True)

        wait_cap = max_wait_seconds if max_wait_seconds is not None else max_lease + 10.0
        deadline = time.monotonic() + wait_cap
        consecutive_transient = 0
        while True:
            st = self.status(job_id)
            if isinstance(st, dict) and st.get("success") is True:
                consecutive_transient = 0
                if st.get("done") is True:
                    if isinstance(st.get("result"), dict):
                        return st["result"]
                    return error(
                        "invalid_response",
                        "Bridge /status completed without a valid result object.",
                        outcome_unknown=bool(st.get("outcome_unknown", True)),
                        job_id=job_id,
                    )
            else:
                err_code = st.get("error", {}).get("code") if isinstance(st, dict) and isinstance(st.get("error"), dict) else None
                if err_code in ("timeout", "disconnected", "http_error", "invalid_response"):
                    consecutive_transient += 1
                    if consecutive_transient > 3:
                        return error(
                            "timeout",
                            "Lost bridge status while long-running operation was active. Outcome is unknown; inspect the Adobe app before retrying.",
                            outcome_unknown=True,
                            job_id=job_id,
                        )
                else:
                    return st
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return error(
                    "timeout",
                    "Long-running operation exceeded max_wait_seconds before completion. Outcome is unknown; inspect the Adobe app before retrying.",
                    outcome_unknown=True,
                    job_id=job_id,
                )
            time.sleep(min(poll_interval, remaining))
