"""GET-only compatibility probe; never discovers agents or changes services."""
from __future__ import annotations
import argparse
import json
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 1024 * 1024


def probe(base, *, opener=urllib.request.urlopen, ca_file=None):
    url = urllib.parse.urlsplit(base)
    if url.scheme not in ('http', 'https') or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError('collector must be an HTTP(S) base URL without credentials/query/fragment')
    if ca_file is not None:
        from .transport import client_context
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=client_context(ca_file))).open
    results = {}
    for component, path in (('health', '/healthz'), ('operations', '/api/operations')):
        status, data = None, None
        try:
            request = urllib.request.Request(base.rstrip('/') + path, headers={'Cache-Control': 'no-cache'}, method='GET')
            with opener(request, timeout=5) as response:
                status = response.status
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise ValueError('response exceeds byte bound')
                data = json.loads(raw)
        except urllib.error.HTTPError as error:
            status = error.code; error.close()
        except (OSError, ValueError):
            results[component] = {'state': 'incompatible_response' if status else 'unreachable', 'http_status': status}
            continue
        if component == 'operations':
            if status == 404: state = 'unsupported_api'
            elif status == 503: state = 'reachable_unhealthy'
            elif status in (401, 403): state = 'access_denied'
            elif (status == 200 and isinstance(data, dict) and type(data.get('schema_version')) is int and data['schema_version'] == 1
                  and isinstance(data.get('coverage'), dict) and isinstance(data.get('storage'), dict)
                  and data['storage'].get('available') is True and isinstance(data.get('incidents'), list)
                  and type(data.get('total')) is int and data['total'] >= 0 and isinstance(data.get('sources'), dict)
                  and isinstance(data.get('aggregates'), dict) and isinstance(data['aggregates'].get('impact'), dict)
                  and isinstance(data['aggregates'].get('actions'), list)):
                state = ('supported_degraded' if data.get('observation_stale') is not False or data.get('detector_error')
                         or data['coverage'].get('complete') is not True or data.get('journal_complete') is not True else 'supported')
            else: state = 'incompatible_response'
        else:
            state = ('healthy' if status == 200 and isinstance(data, dict) and data.get('fresh') is True
                     else 'access_denied' if status in (401, 403) else 'reachable_unhealthy')
        results[component] = {'state': state, 'http_status': status}
    results['compatible'] = results['operations']['state'] in ('supported', 'supported_degraded')
    results['healthy'] = results['operations']['state'] == 'supported' and results['health']['state'] == 'healthy'
    results['qualification'] = 'compatibility_only_not_live_acceptance'
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ca-file'); parser.add_argument('collector'); parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try: result = probe(args.collector,ca_file=args.ca_file)
    except ValueError as error: parser.error(str(error))
    if args.json: print(json.dumps(result, sort_keys=True))
    else:
        for component in ('health', 'operations'):
            record = result[component]
            state = 'UNREACHABLE' if record['state'] == 'unreachable' else record['state']
            print(f"collector {component} {state} {args.collector} HTTP {record['http_status'] or 'unavailable'}")
    return 0 if result['healthy'] else 1 if any(r.get('state') == 'reachable_unhealthy' for r in result.values() if isinstance(r, dict)) else 2


if __name__ == '__main__': raise SystemExit(main())
