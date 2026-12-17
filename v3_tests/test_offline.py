import socket

import pytest


def test_external_dns_is_disabled():
    with pytest.raises(OSError, match="network disabled"):
        socket.getaddrinfo("192.0.2.1", 443, flags=socket.AI_NUMERICHOST)
