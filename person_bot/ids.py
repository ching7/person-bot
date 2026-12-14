"""确定性幂等键与展示用工单号。"""
import hashlib


def key(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:24]


def short(ticket_id: str, seq: int) -> str:
    return f"T-{seq:04d}"


def worker_session(cli: str, ticket_id: str, seq: int) -> str:
    return f"pb-worker-{cli}-{short(ticket_id, seq)}"
