package conformance

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// DiscoveryCase asserts the §9.2 workspace registry the runtime wrote at boot.
// The artifact is a host file, so the certifier supplies the workspace; without
// it the family is dropped from the report.
type DiscoveryCase struct {
	ID               string `json:"id"`
	Level            int    `json:"level"`
	Profile          string `json:"profile,omitempty"`
	ExpectDescriptor struct {
		Fields               []string `json:"fields"`
		URLMatchesTransport  bool     `json:"urlMatchesTransport"`
		WorkspaceRootMatches bool     `json:"workspaceRootMatches"`
		Mode                 string   `json:"mode"`
		PreservesProfile     string   `json:"preservesProfile"`
	} `json:"expectDescriptor"`
}

// WireCase is a transport edge case (spec §2.2): malformed JSON, a batch, a
// notification, a wrong Content-Type or the maxBodyBytes refusal.
type WireCase struct {
	ID                   string            `json:"id"`
	Level                int               `json:"level"`
	Transports           []string          `json:"transports"`
	RawBody              string            `json:"rawBody"`
	RawBodyBytes         int               `json:"rawBodyBytes"`
	Headers              map[string]string `json:"headers"`
	ExpectHTTPStatus     *int              `json:"expectHttpStatus"`
	ExpectError          *CaseError        `json:"expectError"`
	ExpectAlive          bool              `json:"expectAlive"`
	ExpectNoResponse     bool              `json:"expectNoResponse"`
	ExpectNullID         bool              `json:"expectNullId"`
	ExpectBatchResultIDs []interface{}     `json:"expectBatchResultIds"`
	ExpectBatchErrors    map[string]int    `json:"expectBatchErrors"`
}

// DiscoveryProbe points the runner at the registry home and the certified endpoint.
type DiscoveryProbe struct {
	Workspace string
	Home      string
	BaseURL   string
}

// WireProbe points the runner at the HTTP binding used for raw-frame probes.
type WireProbe struct {
	URL   string
	Token string
}

// WithProfile records the adapter profile so profile-scoped families can gate.
func WithProfile(profile string) Option { return func(o *Options) { o.Profile = profile } }

// WithDiscovery enables the discoveryCases family for a workspace registry.
func WithDiscovery(workspace, home, baseURL string) Option {
	return func(o *Options) { o.Discovery = &DiscoveryProbe{Workspace: workspace, Home: home, BaseURL: baseURL} }
}

// WithWireHTTP enables the HTTP wireCases family against the live binding.
func WithWireHTTP(url, token string) Option {
	return func(o *Options) { o.Wire = &WireProbe{URL: url, Token: token} }
}

// runAbsenceCases proves the negative contract: a parameter whose capability the
// handshake does not advertise is refused with -32006, never silently ignored.
func runAbsenceCases(
	dispatcher Dispatcher,
	spec Spec,
	markers Markers,
	options Options,
	capabilities map[string]interface{},
	report *Report,
) {
	for _, tc := range spec.AbsenceCases {
		if capabilityEnabled(capabilities, tc.AbsentCapability) {
			continue
		}
		if capabilityEnabled(capabilities, "readOnly") {
			continue
		}
		if len(tc.Profiles) > 0 && !containsString(tc.Profiles, options.Profile) {
			continue
		}
		result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
		resp := dispatch(dispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
		if errMsg := check(tc, resp, markers); errMsg != "" {
			result.Status, result.Error = "failed", errMsg
		}
		report.Cases = append(report.Cases, result)
	}
}

// runDiscoveryCases reads the registry file once and evaluates every case that
// applies to the certified profile.
func runDiscoveryCases(spec Spec, options Options, report *Report) {
	if options.Discovery == nil || strings.TrimSpace(options.Discovery.Workspace) == "" {
		return
	}
	probe := readRegistry(*options.Discovery)
	for _, tc := range spec.DiscoveryCases {
		profile := tc.Profile
		if profile == "" {
			profile = options.Profile
		}
		if profile == "" {
			continue
		}
		if tc.Profile != "" && options.Profile != "" && tc.Profile != options.Profile {
			continue
		}
		result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
		if errMsg := probe.evaluate(tc, profile); errMsg != "" {
			result.Status, result.Error = "failed", errMsg
		}
		report.Cases = append(report.Cases, result)
	}
}

type registryProbe struct {
	path    string
	root    string
	baseURL string
	mode    os.FileMode
	json    map[string]interface{}
	exists  bool
	err     string
}

func readRegistry(probe DiscoveryProbe) registryProbe {
	result := registryProbe{baseURL: probe.BaseURL}
	root, err := filepath.EvalSymlinks(probe.Workspace)
	if err != nil {
		absolute, absErr := filepath.Abs(probe.Workspace)
		if absErr != nil {
			result.err = "workspace is not resolvable: " + err.Error()
			return result
		}
		root = absolute
	}
	result.root = root
	home := probe.Home
	if home == "" {
		home = os.Getenv("TOKENSAFE_HOME")
	}
	if home == "" {
		userHome, homeErr := os.UserHomeDir()
		if homeErr != nil {
			result.err = "no home directory: " + homeErr.Error()
			return result
		}
		home = filepath.Join(userHome, ".tokensafe")
	}
	digest := sha256.Sum256([]byte(root))
	result.path = filepath.Join(home, "runtimes", hex.EncodeToString(digest[:])[:16]+".json")
	stat, statErr := os.Stat(result.path)
	if statErr != nil {
		if os.IsNotExist(statErr) {
			return result
		}
		result.err = statErr.Error()
		return result
	}
	result.exists = true
	result.mode = stat.Mode().Perm()
	raw, readErr := os.ReadFile(result.path)
	if readErr != nil {
		result.err = readErr.Error()
		return result
	}
	if jsonErr := json.Unmarshal(raw, &result.json); jsonErr != nil {
		result.err = "corrupt registry JSON: " + jsonErr.Error()
	}
	return result
}

func (p registryProbe) evaluate(tc DiscoveryCase, profile string) string {
	if p.err != "" {
		return fmt.Sprintf("descriptor %s is unreadable: %s", p.path, p.err)
	}
	if !p.exists || p.json == nil {
		return fmt.Sprintf("descriptor %s was not written", p.path)
	}
	entry, ok := p.json[profile].(map[string]interface{})
	if !ok {
		return fmt.Sprintf("descriptor has no %s entry (spec §9.2)", profile)
	}
	for _, field := range tc.ExpectDescriptor.Fields {
		if _, found := jsonPathValue(entry, field); !found {
			return fmt.Sprintf("%s entry missing expected field %q", profile, field)
		}
	}
	if tc.ExpectDescriptor.URLMatchesTransport {
		url, _ := entry["url"].(string)
		if url == "" {
			return fmt.Sprintf("%s entry has no url", profile)
		}
		if tcBase := normalizeEndpoint(p.baseURL); tcBase != "" && normalizeEndpoint(url) != tcBase {
			return fmt.Sprintf("descriptor url %q does not match the certified endpoint %q", url, p.baseURL)
		}
	}
	if tc.ExpectDescriptor.WorkspaceRootMatches {
		root, _ := p.json["workspaceRoot"].(string)
		if root != p.root {
			return fmt.Sprintf("workspaceRoot %q is not the canonical workspace %q", root, p.root)
		}
	}
	if tc.ExpectDescriptor.Mode != "" {
		var want uint64
		if _, err := fmt.Sscanf(tc.ExpectDescriptor.Mode, "%o", &want); err == nil && p.mode != os.FileMode(want) {
			return fmt.Sprintf("descriptor mode must be %s, got %#o", tc.ExpectDescriptor.Mode, p.mode)
		}
	}
	if tc.ExpectDescriptor.PreservesProfile != "" {
		if _, ok := p.json[tc.ExpectDescriptor.PreservesProfile].(map[string]interface{}); !ok {
			return fmt.Sprintf("writer did not preserve the %s entry (read-modify-write)", tc.ExpectDescriptor.PreservesProfile)
		}
	}
	return ""
}

// tcURLOf is a small indirection kept for readability in evaluate.
func normalizeEndpoint(value string) string {
	value = strings.Replace(value, "ws://", "http://", 1)
	value = strings.Replace(value, "wss://", "https://", 1)
	value = strings.Replace(value, "://localhost", "://127.0.0.1", 1)
	return strings.TrimRight(value, "/")
}

// runWireCases sends raw frames over HTTP and asserts the §2.2 envelope rules.
func runWireCases(
	dispatcher Dispatcher,
	spec Spec,
	markers Markers,
	options Options,
	report *Report,
) {
	if options.Wire == nil || options.Wire.URL == "" {
		return
	}
	client := &http.Client{Timeout: 30 * time.Second}
	for _, tc := range spec.WireCases {
		if !containsString(tc.Transports, "http") {
			continue
		}
		result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
		if errMsg := runWireCase(client, dispatcher, spec, markers, options, tc); errMsg != "" {
			result.Status, result.Error = "failed", errMsg
		}
		report.Cases = append(report.Cases, result)
	}
}

func runWireCase(
	client *http.Client,
	dispatcher Dispatcher,
	spec Spec,
	markers Markers,
	options Options,
	tc WireCase,
) string {
	payload := tc.RawBody
	if tc.RawBodyBytes > 0 {
		payload = strings.Repeat("x", tc.RawBodyBytes)
	}
	payload = markers.substituteText(payload)
	request, err := http.NewRequest(http.MethodPost, options.Wire.URL, strings.NewReader(payload))
	if err != nil {
		return err.Error()
	}
	request.Header.Set("Content-Type", "application/json")
	for key, value := range tc.Headers {
		request.Header.Set(key, value)
	}
	if options.Wire.Token != "" {
		request.Header.Set("X-OUMV-Session-Token", options.Wire.Token)
	}
	response, err := client.Do(request)
	if err != nil {
		return "transport error: " + err.Error()
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(response.Body)
	if tc.ExpectHTTPStatus != nil && response.StatusCode != *tc.ExpectHTTPStatus {
		return fmt.Sprintf("expected HTTP %d, got %d", *tc.ExpectHTTPStatus, response.StatusCode)
	}
	var single protocol.OumvResponse
	var batch []protocol.OumvResponse
	isBatch := len(strings.TrimSpace(string(body))) > 0 && strings.HasPrefix(strings.TrimSpace(string(body)), "[")
	if len(strings.TrimSpace(string(body))) > 0 {
		if isBatch {
			_ = json.Unmarshal(body, &batch)
		} else if unmarshalErr := json.Unmarshal(body, &single); unmarshalErr != nil {
			return "response is not JSON: " + unmarshalErr.Error()
		}
	}
	if tc.ExpectNoResponse && len(strings.TrimSpace(string(body))) > 0 {
		return fmt.Sprintf("expected no response frame, got %s", truncate(string(body), 200))
	}
	if tc.ExpectNullID {
		if isBatch || len(strings.TrimSpace(string(body))) == 0 {
			return fmt.Sprintf("expected a response echoing id=null, got %s", truncate(string(body), 200))
		}
		if single.ID != nil {
			return fmt.Sprintf("expected a response echoing id=null, got id %v", single.ID)
		}
		if single.Error != nil {
			return fmt.Sprintf("expected a result for id=null, got error %d", single.Error.Code)
		}
	}
	if len(tc.ExpectBatchResultIDs) > 0 || len(tc.ExpectBatchErrors) > 0 {
		if !isBatch {
			return fmt.Sprintf("expected a batch response array, got %s", truncate(string(body), 200))
		}
		want := len(tc.ExpectBatchResultIDs) + len(tc.ExpectBatchErrors)
		if len(batch) != want {
			return fmt.Sprintf("batch must answer exactly %d entries (notifications get none), got %d", want, len(batch))
		}
		byID := map[string]protocol.OumvResponse{}
		for _, entry := range batch {
			byID[fmt.Sprintf("%v", entry.ID)] = entry
		}
		for _, rawID := range tc.ExpectBatchResultIDs {
			id := fmt.Sprintf("%v", rawID)
			entry, ok := byID[id]
			if !ok {
				return fmt.Sprintf("batch response is missing id %q", id)
			}
			if entry.Error != nil {
				return fmt.Sprintf("batch entry %q answered error %d: %s", id, entry.Error.Code, entry.Error.Message)
			}
		}
		for id, code := range tc.ExpectBatchErrors {
			entry, ok := byID[id]
			if !ok {
				return fmt.Sprintf("batch response is missing id %q", id)
			}
			if entry.Error == nil || entry.Error.Code != code {
				return fmt.Sprintf("batch entry %q must answer error %d", id, code)
			}
		}
	}
	if tc.ExpectError != nil {
		if isBatch {
			return "expected a single error response, got a batch array"
		}
		c := Case{ID: tc.ID, Level: tc.Level, ExpectError: tc.ExpectError}
		if errMsg := check(c, &single, markers); errMsg != "" {
			return errMsg
		}
	}
	if tc.ExpectAlive {
		alive := dispatch(dispatcher, tc.ID+"-alive", "oumv/handshake", map[string]interface{}{
			"protocolVersion": spec.ProtocolVersion,
		})
		if alive == nil || alive.Error != nil {
			return "runtime did not stay alive after the probe"
		}
	}
	return ""
}

func containsString(values []string, want string) bool {
	for _, value := range values {
		if value == want {
			return true
		}
	}
	return false
}

func truncate(value string, limit int) string {
	if len(value) <= limit {
		return value
	}
	return value[:limit] + "…"
}
