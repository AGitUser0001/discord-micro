"""TCP settings shared by the HTTP clients Micro makes."""

KEEPALIVE_IDLE = 5
"""Seconds a connection sits quiet before TCP starts probing it (the system
default is usually two hours)."""
KEEPALIVE_INTERVAL = 5
"""Seconds between TCP keepalive probes."""
KEEPALIVE_PROBES = 3
"""Unanswered probes after which TCP gives the connection up, failing its request."""


def keepalive_options() -> list[tuple[int, int, int]]:
  """Socket options that turn TCP keepalive on, probing early: a connection whose
  peer or path silently went away then fails in seconds instead of hanging.

  For an httpx transport: `AsyncHTTPTransport(socket_options=keepalive_options())`.
  """
  import socket

  options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
  # Linux calls the idle time TCP_KEEPIDLE, macOS TCP_KEEPALIVE.
  idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
  for name, value in (
    (idle, KEEPALIVE_IDLE),
    (getattr(socket, "TCP_KEEPINTVL", None), KEEPALIVE_INTERVAL),
    (getattr(socket, "TCP_KEEPCNT", None), KEEPALIVE_PROBES),
  ):
    if name is not None:
      options.append((socket.IPPROTO_TCP, name, value))
  return options
