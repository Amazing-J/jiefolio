"""Select a route for the Mac public collectors without changing system settings."""

import runpy
import socket
import sys
import urllib.request
from urllib.parse import urlsplit


def active_loopback_proxies(system, environment):
    checked = {}
    proxies = {}
    for protocol in ('http', 'https'):
        for candidates in (system, environment):
            url = candidates.get(protocol, '')
            try:
                target = urlsplit(url)
                port = target.port
            except ValueError:
                continue
            if (target.scheme != 'http' or target.hostname not in ('localhost', '127.0.0.1', '::1')
                    or not port or target.username is not None or target.password is not None
                    or target.path not in ('', '/') or target.query or target.fragment):
                continue
            endpoint = (target.hostname, port)
            if endpoint not in checked:
                try:
                    with socket.create_connection(endpoint, timeout=.3):
                        checked[endpoint] = True
                except OSError:
                    checked[endpoint] = False
            if checked[endpoint]:
                proxies[protocol] = url
                break
    return proxies


def main():
    read_system = getattr(urllib.request, 'getproxies_macosx_sysconf', dict)
    proxies = active_loopback_proxies(read_system(), urllib.request.getproxies_environment())
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler(proxies)))
    print('Public source network: ' + ('active loopback proxy' if proxies else 'direct'), file=sys.stderr)
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name='__main__')


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    main()
