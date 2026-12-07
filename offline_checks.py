"""Reproducible local acceptance: forbid accidental account HTTP/inference/network.

Fixtures may explicitly replace these boundaries. Real Chromium is sandboxed
and uses the production deny-network proxy/DNS or loopback-only fixture server.
Public dependency installation and the future real pilot are separate commands.
"""
import ipaddress
from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch
import http_api


def main():
    original_dns, original_connect, original_popen = socket.getaddrinfo, socket.socket.connect, subprocess.Popen
    def dns(host, *args, **kwargs):
        if str(host) not in ('localhost','127.0.0.1','::1', 'None') and host is not None:
            raise AssertionError('offline_acceptance_denies_external_DNS')
        return original_dns(host,*args,**kwargs)
    def connect(sock, address):
        if isinstance(address, tuple) and not ipaddress.ip_address(address[0]).is_loopback:
            raise AssertionError('offline_acceptance_denies_external_socket')
        return original_connect(sock,address)
    def popen(args,*rest,**kwargs):
        if isinstance(args,(list,tuple)) and args and 'codex' in Path(str(args[0])).name.lower() and 'exec' in args and '--help' not in args:
            raise AssertionError('offline_acceptance_denies_real_model_exec')
        return original_popen(args,*rest,**kwargs)
    with patch.object(http_api.OPENER,'open',side_effect=AssertionError('offline_acceptance_denies_account_HTTP')), \
         patch('socket.getaddrinfo',side_effect=dns), patch.object(socket.socket,'connect',connect), \
         patch('subprocess.Popen',side_effect=popen):
        suite=unittest.defaultTestLoader.discover(str(Path(__file__).parent/'tests'))
        result=unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__=='__main__': raise SystemExit(main())
