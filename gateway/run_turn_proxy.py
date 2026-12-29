"""Process-local settlement at the proxy's HTTP boundary."""
import json

from gateway.platforms.event import ProcessingOutcome, settle_replay_completion


def reserve_proxy_turn(event):
    """Consume the callback before sending; retain only the fenced rollback."""
    restore = getattr(event._gateway_replay_completion, "restore", None)
    return restore if callable(restore) and settle_replay_completion(event, ProcessingOutcome.SUCCESS) else None


def restore_proxy_refusal(restore, rejection_codes, status, body):
    expected = rejection_codes.get(str(status))
    if expected:
        try:
            code = json.loads(body)["error"]["code"]
        except (ValueError, TypeError, KeyError):
            return
        if code == expected:
            restore()
