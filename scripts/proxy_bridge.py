#!/usr/bin/env python3
"""Expose a loopback-only HTTP proxy to this Compose network only."""

from __future__ import annotations

import ipaddress
import os
import selectors
import socket
import socketserver
import subprocess
from urllib.parse import urlsplit
from urllib.request import getproxies


def parse_loopback_http_proxy(proxy_url: str) -> tuple[str, int]:
    parsed = urlsplit(proxy_url)
    if parsed.scheme != "http" or not parsed.hostname:
        raise ValueError("The host proxy must be an HTTP proxy.")
    if parsed.username or parsed.password:
        raise ValueError("Authenticated host proxies are not supported by the local bridge.")
    host = parsed.hostname.lower()
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = host == "localhost"
    if not is_loopback:
        raise ValueError("The configured host proxy must listen on loopback.")
    try:
        port = parsed.port or 80
    except ValueError as exc:
        raise ValueError("The configured host proxy has an invalid port.") from exc
    return host, port


def is_allowed_source(address: str, network: str) -> bool:
    try:
        return ipaddress.ip_address(address) in ipaddress.ip_network(network, strict=False)
    except ValueError:
        return False


def _configured_proxy() -> tuple[str, int]:
    proxies = getproxies()
    configured = [proxies[key] for key in ("http", "https", "all") if proxies.get(key)]
    if not configured:
        raise ValueError("No host HTTP proxy was found in the current environment.")
    targets = {parse_loopback_http_proxy(value) for value in configured}
    if len(targets) != 1:
        raise ValueError("HTTP and HTTPS proxy settings must point to the same loopback listener.")
    return targets.pop()


def _network_value(name: str, template: str) -> str:
    result = subprocess.run(
        ["docker", "network", "inspect", name, "--format", template],
        capture_output=True,
        text=True,
        check=True,
    )
    value = result.stdout.strip()
    if not value:
        raise RuntimeError(f"Docker network {name} has no IPv4 configuration.")
    return value


class _ProxyBridgeHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        address = self.client_address[0]
        if not is_allowed_source(address, self.server.allowed_subnet):
            return
        try:
            upstream = socket.create_connection(self.server.upstream, timeout=5)
        except OSError:
            return
        self.request.settimeout(None)
        upstream.settimeout(None)
        with upstream, selectors.DefaultSelector() as selector:
            selector.register(self.request, selectors.EVENT_READ, upstream)
            selector.register(upstream, selectors.EVENT_READ, self.request)
            while selector.get_map():
                for key, _ in selector.select(timeout=180):
                    source = key.fileobj
                    target = key.data
                    try:
                        payload = source.recv(65536)
                    except OSError:
                        payload = b""
                    if not payload:
                        selector.unregister(source)
                        try:
                            target.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    try:
                        target.sendall(payload)
                    except OSError:
                        return


class _ThreadingProxyBridge(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], upstream: tuple[str, int], allowed_subnet: str):
        self.upstream = upstream
        self.allowed_subnet = allowed_subnet
        super().__init__(address, _ProxyBridgeHandler)


def main() -> int:
    try:
        upstream = _configured_proxy()
        gateway = _network_value("bridge", "{{(index .IPAM.Config 0).Gateway}}")
        project = os.getenv("COMPOSE_PROJECT_NAME", "tg-bot")
        allowed_subnet = _network_value(f"{project}_default", "{{(index .IPAM.Config 0).Subnet}}")
        ipaddress.ip_address(gateway)
        ipaddress.ip_network(allowed_subnet, strict=False)
        with _ThreadingProxyBridge((gateway, upstream[1]), upstream, allowed_subnet) as server:
            print(
                f"HTTP proxy bridge listening on host.docker.internal:{upstream[1]} "
                f"for Docker subnet {allowed_subnet}; press Ctrl+C to stop.",
                flush=True,
            )
            server.serve_forever()
    except KeyboardInterrupt:
        print("HTTP proxy bridge stopped.", flush=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print(
            "Could not start HTTP proxy bridge. Check the host proxy and Docker networks.",
            flush=True,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
