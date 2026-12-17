import socket

import pytest


def test_external_dns_is_disabled():
    with pytest.raises(OSError, match="network disabled"):
        socket.getaddrinfo("example.invalid", 443)
