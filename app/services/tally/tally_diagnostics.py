"""Connection diagnostics are advisory; authorization stays in existing services."""
import hashlib
import re

_MIN_SUPPORTED_CONNECTOR_VERSION = (3, 1, 0)
_SEMVER_RE = re.compile(r'^(\d+)\.(\d+)\.(\d+)$')


def _is_supported_connector_version(raw) -> bool:
    match = _SEMVER_RE.fullmatch(str(raw or '').strip())
    if not match:
        return False
    return tuple(int(part) for part in match.groups()) >= _MIN_SUPPORTED_CONNECTOR_VERSION


def live_key(device, identity):
    suffix = hashlib.sha256((device.credential_hash + ':' + identity).encode()).hexdigest()
    return 'tally:live-proof:' + device.id + ':' + suffix


def connection_state(paired, online, diagnostics, companies):
    if not paired: return 'setup_needed'
    if not online: return 'connector_offline'
    if not diagnostics or not _is_supported_connector_version(diagnostics.get('connector_version')): return 'update_required'
    if not diagnostics.get('startup_configured'): return 'setup_needed'
    if diagnostics.get('tally_state') == 'closed': return 'tally_closed'
    if diagnostics.get('tally_state') != 'available': return 'tally_unreachable'
    if not companies: return 'company_approval_needed'
    if any(not c.get('reachable') for c in companies): return 'company_unavailable'
    if not all(c.get('stock_read_verified') for c in companies): return 'checking'
    return 'live_available'
