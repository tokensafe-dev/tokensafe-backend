package transport

import (
	"net"
	"net/http"
	"net/url"
	"strings"
)

// OriginPolicy is the single cross-site guard shared by every OUMV binding
// (HTTP RPC, CORS preflight, SSE, WebSocket upgrade) and every framework adapter.
//
//   - Origin: a request that carries `Origin` is accepted only when the origin's
//     host is loopback (localhost, *.localhost, 127.0.0.0/8, ::1 over http/https,
//     any port) or it matches an entry of AllowedOrigins (`*` in an explicit
//     allowlist is an operator choice and admits any origin). The opaque origin
//     `null` is always refused. Requests without `Origin` are unaffected.
//   - Host (DNS rebinding): when no token is configured the `Host` hostname must be
//     loopback or listed in AllowedHosts; a configured token skips this check.
type OriginPolicy struct {
	AllowedOrigins []string
	AllowedHosts   []string
	// TokenConfigured disables the Host check: a rebinding page cannot present
	// the session token.
	TokenConfigured bool
}

// OriginDecision is the outcome of OriginPolicy.Check.
type OriginDecision struct {
	// Allowed is false when the request must be refused with 403 and no CORS headers.
	Allowed bool
	// Reason explains a refusal (written as the 403 body).
	Reason string
	// AllowOrigin is the value for Access-Control-Allow-Origin ("" = emit none).
	// It is only ever a reflected, accepted origin — never `*`.
	AllowOrigin string
}

// Check applies the Origin and Host rules to r.
func (p OriginPolicy) Check(r *http.Request) OriginDecision {
	if !p.TokenConfigured && !p.hostAllowed(r.Host) {
		return OriginDecision{Reason: "Forbidden host"}
	}
	origin, present := r.Header["Origin"]
	if !present || len(origin) == 0 {
		return OriginDecision{Allowed: true}
	}
	value := strings.TrimSpace(origin[0])
	if value == "" || strings.EqualFold(value, "null") {
		return OriginDecision{Reason: "Forbidden origin"}
	}
	if IsLoopbackOrigin(value) || p.originListed(value) {
		return OriginDecision{Allowed: true, AllowOrigin: value}
	}
	return OriginDecision{Reason: "Forbidden origin"}
}

// Guard checks r and, on refusal, writes a bare 403 (no CORS headers). It reports
// whether the caller may continue.
func (p OriginPolicy) Guard(w http.ResponseWriter, r *http.Request) (OriginDecision, bool) {
	d := p.Check(r)
	if !d.Allowed {
		http.Error(w, d.Reason, http.StatusForbidden)
		return d, false
	}
	return d, true
}

func (p OriginPolicy) originListed(origin string) bool {
	for _, o := range p.AllowedOrigins {
		o = strings.TrimSpace(o)
		if o == "*" || strings.EqualFold(strings.TrimSuffix(o, "/"), origin) {
			return true
		}
	}
	return false
}

func (p OriginPolicy) hostAllowed(hostHeader string) bool {
	hostHeader = strings.TrimSpace(hostHeader)
	if hostHeader == "" {
		return false
	}
	hostname := hostnameOf(hostHeader)
	if IsLoopbackHostname(hostname) {
		return true
	}
	for _, h := range p.AllowedHosts {
		h = strings.TrimSpace(h)
		if h == "" {
			continue
		}
		if h == "*" || strings.EqualFold(h, hostHeader) || strings.EqualFold(hostnameOf(h), hostname) {
			return true
		}
	}
	return false
}

// hostnameOf strips the port and IPv6 brackets from a Host header value.
func hostnameOf(hostport string) string {
	if h, _, err := net.SplitHostPort(hostport); err == nil {
		return h
	}
	return strings.TrimSuffix(strings.TrimPrefix(hostport, "["), "]")
}

// IsLoopbackHostname reports whether a bare hostname (no port) is loopback:
// localhost, *.localhost, 127.0.0.0/8 or ::1.
func IsLoopbackHostname(host string) bool {
	h := strings.TrimSuffix(strings.ToLower(strings.TrimSpace(host)), ".")
	if h == "" {
		return false
	}
	if h == "localhost" || strings.HasSuffix(h, ".localhost") {
		return true
	}
	ip := net.ParseIP(strings.TrimSuffix(strings.TrimPrefix(h, "["), "]"))
	return ip != nil && ip.IsLoopback()
}

// IsLoopbackOrigin reports whether a serialized origin is http(s) on a loopback host.
func IsLoopbackOrigin(origin string) bool {
	u, err := url.Parse(origin)
	if err != nil || u.User != nil || u.Host == "" {
		return false
	}
	switch strings.ToLower(u.Scheme) {
	case "http", "https":
	default:
		return false
	}
	return IsLoopbackHostname(u.Hostname())
}
