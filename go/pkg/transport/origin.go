package transport

import (
	"encoding/json"
	"net"
	"net/http"
	"net/url"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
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

// The §2.2 (revision v1.21) data.reason tokens the 403 carries.
const (
	ReasonOriginNotAllowed = "origin_not_allowed"
	ReasonHostNotAllowed   = "host_not_allowed"
)

// OriginDecision is the outcome of OriginPolicy.Check.
type OriginDecision struct {
	// Allowed is false when the request must be refused with 403 and no CORS headers.
	Allowed bool
	// Reason is the §2.2 data.reason token for a refusal (origin_not_allowed /
	// host_not_allowed); the §5.1 envelope is written by Guard.
	Reason string
	// AllowOrigin is the value for Access-Control-Allow-Origin ("" = emit none).
	// It is only ever a reflected, accepted origin — never `*`.
	AllowOrigin string
}

// Check applies the Origin and Host rules to r.
func (p OriginPolicy) Check(r *http.Request) OriginDecision {
	if !p.TokenConfigured && !p.hostAllowed(r.Host) {
		return OriginDecision{Reason: ReasonHostNotAllowed}
	}
	origin, present := r.Header["Origin"]
	fetchSite := strings.ToLower(strings.TrimSpace(r.Header.Get("Sec-Fetch-Site")))
	if !present || len(origin) == 0 {
		if fetchSite == "cross-site" && !p.TokenConfigured {
			return OriginDecision{Reason: ReasonOriginNotAllowed}
		}
		return OriginDecision{Allowed: true}
	}
	value := strings.TrimSpace(origin[0])
	if value == "" || strings.EqualFold(value, "null") {
		return OriginDecision{Reason: ReasonOriginNotAllowed}
	}
	if fetchSite == "cross-site" && !p.originListed(value) {
		return OriginDecision{Reason: ReasonOriginNotAllowed}
	}
	if IsLoopbackOrigin(value) || p.originListed(value) {
		return OriginDecision{Allowed: true, AllowOrigin: value}
	}
	return OriginDecision{Reason: ReasonOriginNotAllowed}
}

// Guard checks r and, on refusal, writes a bare 403 (no CORS headers). It reports
// whether the caller may continue.
func (p OriginPolicy) Guard(w http.ResponseWriter, r *http.Request) (OriginDecision, bool) {
	d := p.Check(r)
	if !d.Allowed {
		// Spec §2.2 (v1.21): 403 with the §5.1 registry envelope and the failing
		// check in data.reason, not a bare text line a client cannot classify.
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusForbidden)
		_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
			Code:    protocol.ErrPermissionDenied,
			Message: "PERMISSION_DENIED: request Origin or Host is not allowed",
			Data:    map[string]string{"reason": d.Reason},
		}))
		return d, false
	}
	return d, true
}

func (p OriginPolicy) originListed(origin string) bool {
	for _, o := range p.AllowedOrigins {
		o = strings.TrimSpace(o)
		if o == "" || o == "*" {
			continue
		}
		if strings.EqualFold(strings.TrimSuffix(o, "/"), strings.TrimSuffix(origin, "/")) {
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
		if h == "" || h == "*" {
			continue
		}
		if strings.EqualFold(h, hostHeader) || strings.EqualFold(hostnameOf(h), hostname) {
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
	if u.Path != "" || u.RawQuery != "" || u.Fragment != "" {
		return false
	}
	switch strings.ToLower(u.Scheme) {
	case "http", "https":
	default:
		return false
	}
	return IsLoopbackHostname(u.Hostname())
}
