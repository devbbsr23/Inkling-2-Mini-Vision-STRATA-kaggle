"""SSRF protection + sanitising of untrusted web content. stdlib only."""
import ipaddress, re, socket, threading, time, urllib.parse

class Blocked(Exception):
    """A URL or request was refused by the security policy (the message is safe to show to the model)."""

_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "64:ff9b::/96", "100::/64", "2001::/32", "2001:db8::/32", "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8")]
BLOCKED_HOSTS = {"localhost", "metadata", "metadata.google.internal", "instance-data", "kubernetes.default", "host.docker.internal"}
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet", ".private", ".cluster.local")

def ip_public(addr):
    ip = ipaddress.ip_address(str(addr).split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped is not None: ip = ip.ipv4_mapped
    if any(ip.version == n.version and ip in n for n in _NETS): return False
    return bool(ip.is_global)

_cache, _lock = {}, threading.Lock()
def resolve_public(host, port, ttl=60):
    """All addresses of host must be public, otherwise the whole host is refused (blocks mixed A records / rebinding to internal IPs)."""
    key = (host, port); now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl: return list(hit[1])
    try: ipaddress.ip_address(host); infos = [host]
    except ValueError:
        try: infos = sorted({ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
        except socket.gaierror as e: raise Blocked(f"DNS lookup failed for {host}: {e.strerror or e}")
    if not infos: raise Blocked(f"no address for {host}")
    bad = [a for a in infos if not ip_public(a)]
    if bad: raise Blocked(f"host {host} resolves to a non-public address ({bad[0]}); internal/private/metadata targets are blocked")
    infos.sort(key=lambda a: ":" in a)                      # IPv4 first
    with _lock: _cache[key] = (now, infos)
    return list(infos)

def check_url(url, ports=(80, 443)):
    """Validate a URL for outbound fetching. Returns (SplitResult, host, port, [public ips]). Raises Blocked."""
    if not isinstance(url, str) or not url.strip(): raise Blocked("empty URL")
    if len(url) > 2048: raise Blocked("URL too long")
    if re.search(r"[\x00-\x20\x7f\\]", url): raise Blocked("URL contains whitespace/control characters or backslashes")
    try: p = urllib.parse.urlsplit(url)
    except ValueError: raise Blocked("malformed URL")
    if p.scheme.lower() not in ("http", "https"): raise Blocked(f"only http and https URLs are allowed (got '{p.scheme}')")
    if "@" in p.netloc or p.username or p.password: raise Blocked("URLs with embedded credentials are not allowed")
    host = (p.hostname or "").lower().rstrip(".")
    if not host: raise Blocked("URL has no host")
    try: port = p.port or (443 if p.scheme.lower() == "https" else 80)
    except ValueError: raise Blocked("invalid port")
    if port not in ports: raise Blocked(f"port {port} is not allowed (allowed: {sorted(ports)})")
    if host in BLOCKED_HOSTS or host.endswith(BLOCKED_SUFFIXES): raise Blocked(f"host '{host}' is blocked (internal name)")
    return p, host, port, resolve_public(host, port)

# ------------------------------------------------------------------ untrusted content ------------------------------------------------
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_TAGS = re.compile(r"<(/?)\s*(tool_call|tool_response|tool_calls|function|parameter|think|thinking|reasoning|im_start|im_end|system|assistant|\|)", re.I)
def sanitize_text(s):
    """Strip control/bidi characters and neutralise chat-template / tool-call markers that could confuse the model's parser."""
    s = _CTRL.sub("", str(s))
    return _TAGS.sub(lambda m: "<\u200b" + m.group(1) + m.group(2), s)

def sanitize_obj(o, skip=("path",)):
    if isinstance(o, str): return sanitize_text(o)
    if isinstance(o, list): return [sanitize_obj(x, skip) for x in o]
    if isinstance(o, dict): return {k: (v if k in skip else sanitize_obj(v, skip)) for k, v in o.items()}
    return o
