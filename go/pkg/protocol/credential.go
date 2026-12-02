package protocol

import (
	"crypto/sha256"
	"encoding/hex"
)

// CredentialFingerprint is the SHA-256 of the auth token a runtime binds a handshake
// session to (spec §3, wire 1.11.0). The empty token (tokenless loopback) maps to the
// empty string; the token itself is never stored on the session.
func CredentialFingerprint(token string) string {
	if token == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}
