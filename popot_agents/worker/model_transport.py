"""OpenAI-compatible requests, retry budgets and provider errors."""

import json
import ssl
import time
import uuid
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from urllib import error, request

from popot_agents import progress
from popot_agents.progress import (
    redact_text,
    select_worker_model,
    trace_output,
    worker_model_response,
)
from popot_agents.runtime_config import MEMORY, RUNTIME


class _TurnDeadlineExceeded(RuntimeError):
    pass


class _FinalAnswerRequired(RuntimeError):
    pass


class _ModelRequestError(RuntimeError):
    def __init__(self, message, *, retryable, retry_after=None, http_status=None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.http_status = http_status


class _NetworkOffline(_ModelRequestError):
    def __init__(self):
        super().__init__('Provider connection unavailable', retryable=False)


class _ProviderDnsBlocked(_ModelRequestError):
    def __init__(self):
        super().__init__('Provider hostname could not be resolved after the recovery attempt',
                         retryable=False, http_status=502)


def _attempt_timeout(remaining_seconds, retry_deadline, failure):
    try:
        remaining = remaining_seconds() or 0
    except _TurnDeadlineExceeded:
        if failure.http_status is not None:
            raise failure from None
        raise
    timeout = min(RUNTIME['timeouts']['model_request_seconds'], remaining)
    if retry_deadline is not None:
        timeout = min(timeout, retry_deadline - time.monotonic())
    if timeout < RUNTIME['timeouts']['min_turn_seconds']:
        raise failure
    return timeout


def _retry_after_seconds(exc):
    if exc.code not in {429, 503} or not exc.headers:
        return None
    hint = exc.headers.get('Retry-After', '')
    if not hint:
        return None
    try:
        if hint.isascii() and hint.isdecimal():
            return int(hint)
        return max(0, parsedate_to_datetime(hint).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None


def _memory_summary_failure(exc):
    delay = 0.5
    if isinstance(exc, error.HTTPError):
        delay = max(delay, _retry_after_seconds(exc) or 0)
        exc.close()
        if (exc.headers or {}).get('X-Popot-DNS') == 'blocked' or exc.code not in {429, 502, 503, 504}:
            raise
        return f'http_{exc.code}', delay
    cause = getattr(exc, 'reason', exc)
    if not isinstance(cause, (ConnectionResetError, TimeoutError, IncompleteRead)):
        raise
    reason = 'connection_reset' if isinstance(cause, ConnectionResetError) else type(cause).__name__
    return reason, delay


def _memory_summary_attempt(call, model, attempt, deadline, transport_attempt):
    timeout = min(MEMORY['timeouts']['memory_summary_seconds'], deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError('Memory summary deadline exceeded')
    request_id = uuid.uuid4().hex
    call.add_header('X-Popot-Request-Id', request_id)
    select_worker_model(model)
    progress.trace_event('memory_summary_request', attempt=attempt, transport_attempt=transport_attempt, request_id=request_id)
    try:
        with request.urlopen(call, timeout=timeout) as response:
            extraction = json.load(response)
            if isinstance(extraction, dict):
                worker_model_response(getattr(response, 'headers', None), extraction.get('model'),
                                      request_id=request_id)
            return extraction, None
    except (OSError, IncompleteRead) as exc:
        reason, delay = _memory_summary_failure(exc)
        return None, (reason, delay, exc)


def _request_memory_summary(call, model, dataset, attempt, deadline):
    """Retry transient generation failures once, sharing one deadline across attempts."""
    extraction, failure = _memory_summary_attempt(call, model, attempt, deadline, 1)
    if failure is None:
        return extraction
    reason, delay, exc = failure
    if deadline - time.monotonic() - delay < RUNTIME['timeouts']['min_turn_seconds']:
        raise exc
    progress.trace_event('memory_summary_retry', dataset=dataset, reason=reason, delay_seconds=delay)
    time.sleep(delay)
    extraction, failure = _memory_summary_attempt(call, model, attempt, deadline, 2)
    if failure is None:
        return extraction
    raise failure[2]


def _model_transport_failure(exc, timeout, started_at, configured_attempts, event):
    cause = getattr(exc, 'reason', exc)
    if isinstance(cause, TimeoutError):
        elapsed = time.monotonic() - started_at
        progress.trace_event('model_timeout', elapsed_seconds=round(elapsed, 1), timeout_seconds=round(timeout, 3), **event)
        return _ModelRequestError(
            f"model request timed out (round={event['round']}, socket timeout={timeout:.1f}s, "
            f"elapsed={elapsed:.1f}s, attempt={event['attempt']}/{configured_attempts})", retryable=True)
    progress.trace_event('model_transport_error', error_type=type(exc).__name__, **event)
    if isinstance(cause, (IncompleteRead, ssl.SSLEOFError)):
        return _ModelRequestError('model response interrupted before a complete response', retryable=True)
    if isinstance(cause, ssl.SSLError):
        return _ModelRequestError('model endpoint TLS connection failed', retryable=False)
    return _ModelRequestError('model endpoint is unreachable', retryable=True)


def _model_http_failure(call, exc, event):
    worker_model_response(exc.headers, **event)
    status = exc.code
    retry_after = _retry_after_seconds(exc)
    exc.close()
    progress.trace_event('model_http_error', status=status, **event)
    if call.get_header('X-popot-network-wait') == '1' and (exc.headers or {}).get('X-Popot-Network') == 'offline':
        return None, _NetworkOffline(), False
    if (exc.headers or {}).get('X-Popot-DNS') == 'blocked':
        return None, _ProviderDnsBlocked(), False
    return None, _ModelRequestError(f'model endpoint returned HTTP {status}',
        retryable=status in {429, 502, 503, 504}, retry_after=retry_after, http_status=status), False


def _model_attempt(call, timeout, configured_attempts, messages, schemas, model, event):
    started_at = time.monotonic()
    request_id = uuid.uuid4().hex
    # Correlation must survive the same redaction applied to trace events.
    while redact_text(request_id) != request_id:
        request_id = uuid.uuid4().hex
    event = {**event, 'request_id': request_id}
    call.add_header('X-Popot-Request-Id', request_id)
    select_worker_model(model)
    progress.trace_event('model_request', message_count=len(messages), timeout_seconds=round(timeout, 3),
           available_tools=[schema['function']['name'] for schema in schemas], **event)
    trace_output(f"LLM request started round={event['round']} attempt={event['attempt']}")
    try:
        with request.urlopen(call, timeout=timeout) as response:
            result = json.load(response)
            response_headers = getattr(response, 'headers', None)
    except error.HTTPError as exc:
        return _model_http_failure(call, exc, event)
    except ConnectionResetError:
        progress.trace_event('model_transport_error', error_type='ConnectionResetError', **event)
        return None, _ModelRequestError('model connection reset before a complete response', retryable=True), True
    except (OSError, IncompleteRead) as exc:
        return None, _model_transport_failure(exc, timeout, started_at, configured_attempts, event), False
    try:
        reported_model = result.get('model')
        choices = result.get('choices') or []
        message = (choices[0].get('message') or {}) if choices else {}
        tool_count = len(message.get('tool_calls') or [])
    except (AttributeError, TypeError, KeyError):
        return None, _ModelRequestError('Invalid model response envelope', retryable=False), False
    worker_model_response(response_headers, reported_model, **event)
    trace_output(f'LLM response received after {time.monotonic() - started_at:.1f}s')
    progress.trace_event('model_response', tool_calls=tool_count, **event)
    return result, None, False


def _remaining_retry_budget(remaining_seconds, failure):
    if not failure.retryable:
        raise failure
    try:
        return remaining_seconds() or 0
    except (_TurnDeadlineExceeded, _FinalAnswerRequired) as exc:
        if failure.http_status == 429 or failure.retry_after or (isinstance(exc, _TurnDeadlineExceeded) and failure.http_status is not None):
            raise failure from None
        raise


def _retry_pause(attempt, remaining, retry_deadline, failure):
    available = min(remaining, retry_deadline - time.monotonic()) - RUNTIME['timeouts']['min_turn_seconds']
    retry_after = failure.retry_after or 0
    if available <= retry_after:
        raise failure
    delay = max(min(2 ** min(attempt, 4), 15), retry_after)
    if delay >= available:
        # Keep the last viable request window without retrying in a tight loop.
        return retry_after, True
    return delay, False


def _model_request(call, *, round_number, messages, schemas, remaining_seconds, final=False, model=None, memory=None):
    """Retry only completion generation; tools run after a complete response."""
    configured_attempts = 1 + RUNTIME['model']['request_retries']
    attempts = configured_attempts if final else max(2, configured_attempts)
    retry_deadline = None
    failure = _ModelRequestError('Insufficient model request budget', retryable=True)
    last_retry = False
    attempt = 1
    while True:
        timeout = _attempt_timeout(remaining_seconds, retry_deadline, failure)
        attempt_start = time.monotonic()
        result, failure, reset = _model_attempt(
            call, timeout, configured_attempts, messages, schemas, model, {'round': round_number, 'attempt': attempt})
        if memory is not None:
            memory.record_request(call.get_header('X-popot-request-id'), messages, result, failure,
                                  time.monotonic() - attempt_start)
        if failure is None:
            return result
        remaining = _remaining_retry_budget(remaining_seconds, failure)
        limit = attempts if reset else configured_attempts
        if last_retry or attempt >= limit:
            raise failure
        if retry_deadline is None:
            retry_deadline = time.monotonic() + RUNTIME['model']['request_retry_window_seconds']
        delay, last_retry = _retry_pause(attempt, remaining, retry_deadline, failure)
        progress.trace_event('model_retry', round=round_number, next_attempt=attempt + 1,
               reason=str(failure), remaining_seconds=round(remaining, 3), delay_seconds=round(delay, 3))
        if delay:
            time.sleep(delay)
        attempt += 1
