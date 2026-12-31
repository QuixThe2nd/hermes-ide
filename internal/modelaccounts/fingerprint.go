package modelaccounts

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
)

// FingerprintPrefix marks every secret fingerprint the bridge emits. The
// Python adapter verifies env-resolved secrets against exactly this shape
// ("sha256:" + first 16 hex of sha256(secret)), matching the z.ai wallet
// env-seeding convention already stored in auth.json.
const FingerprintPrefix = "sha256:"

// SecretFingerprint fingerprints a raw secret. The output identifies a
// credential without ever exposing it and is safe to persist.
func SecretFingerprint(secret string) string {
	sum := sha256.Sum256([]byte(secret))
	return FingerprintPrefix + hex.EncodeToString(sum[:])[:16]
}

// keyHash hashes stable identity material into a 16-hex row-key fragment.
func keyHash(material string) string {
	sum := sha256.Sum256([]byte(material))
	return hex.EncodeToString(sum[:])[:16]
}

// validStoredFingerprint reports whether value looks like a fingerprint the
// pool recorded for an env-seeded secret.
func validStoredFingerprint(value string) bool {
	if !strings.HasPrefix(value, FingerprintPrefix) {
		return false
	}
	rest := value[len(FingerprintPrefix):]
	if len(rest) != 16 {
		return false
	}
	_, err := hex.DecodeString(rest)
	return err == nil
}
