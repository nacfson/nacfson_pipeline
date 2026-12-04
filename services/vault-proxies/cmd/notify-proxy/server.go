package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"sort"
	"strings"
	"sync"
	"time"

	"nacfson_pipeline/services/vault-proxies/internal/podid"
)

const (
	maxNotifyBodyBytes = 2 << 20
	maxAdminBodyBytes  = 4 << 10

	selfTestNamespace = "__selftest_ns__"
	selfTestAppLabel  = "__selftest_pod__"
	adminCSRFHeader   = "X-Requested-With"
	adminCSRFValue    = "vault-notify-proxy-admin"
)

type selfTestIdentityKey struct{}

type Grant struct {
	Channel   string
	Namespace string
	AppLabel  string
}

func validChannelName(s string) bool {
	if s == "" || len(s) > 63 {
		return false
	}
	for _, r := range s {
		switch {
		case r >= 'a' && r <= 'z', r >= '0' && r <= '9', r == '-':
		default:
			return false
		}
	}
	return true
}

func ParseGrants(s string) ([]Grant, error) {
	if strings.TrimSpace(s) == "" {
		return nil, nil
	}
	var grants []Grant
	for _, entry := range strings.Split(s, ",") {
		parts := strings.Split(strings.TrimSpace(entry), ":")
		if len(parts) != 3 {
			return nil, fmt.Errorf("grant %q must be channel:namespace:app", entry)
		}
		g := Grant{Channel: strings.TrimSpace(parts[0]), Namespace: strings.TrimSpace(parts[1]), AppLabel: strings.TrimSpace(parts[2])}
		if !validChannelName(g.Channel) {
			return nil, fmt.Errorf("grant %q has an invalid channel name", entry)
		}
		if g.Namespace == "" || g.AppLabel == "" {
			return nil, fmt.Errorf("grant %q has an empty namespace or app", entry)
		}
		grants = append(grants, g)
	}
	return grants, nil
}

type VaultStore interface {
	CheckAuth(ctx context.Context) error
	LoadWebhook(ctx context.Context, channel string) (string, error)
	SaveWebhook(ctx context.Context, channel, url string) error
	DeleteWebhook(ctx context.Context, channel string) error
}

type NotifyProxyConfig struct {
	DataAddr  string
	AdminAddr string
	Grants    []Grant
	Resolve   func(ctx context.Context, ip string) (*podid.Identity, error)
	Vault     VaultStore
	Send      func(ctx context.Context, url string, n Notification) error

	Logger *slog.Logger
}

type channelState struct {
	webhook   []byte
	grants    []string
	sent      int
	failed    int
	lastError string
	gen       uint64
}

type NotifyProxy struct {
	cfg      NotifyProxyConfig
	log      *slog.Logger
	dataMux  http.Handler
	adminMux http.Handler

	mu       sync.Mutex
	channels map[string]*channelState

	selfTestMu    sync.Mutex
	startupPassed bool
	preloaded     bool
}

func NewNotifyProxy(cfg NotifyProxyConfig) *NotifyProxy {
	p := &NotifyProxy{cfg: cfg, log: cfg.Logger, channels: map[string]*channelState{}}
	if p.log == nil {
		p.log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
	for _, g := range cfg.Grants {
		cs, ok := p.channels[g.Channel]
		if !ok {
			cs = &channelState{}
			p.channels[g.Channel] = cs
		}
		caller := g.Namespace + "/" + g.AppLabel
		seen := false
		for _, existing := range cs.grants {
			if existing == caller {
				seen = true
				break
			}
		}
		if !seen {
			cs.grants = append(cs.grants, caller)
		}
	}
	for _, cs := range p.channels {
		sort.Strings(cs.grants)
	}
	p.dataMux = p.buildDataMux()
	p.adminMux = p.buildAdminMux()
	return p
}

func (p *NotifyProxy) DataMux() http.Handler  { return p.dataMux }
func (p *NotifyProxy) AdminMux() http.Handler { return p.adminMux }

func (p *NotifyProxy) buildDataMux() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/notify/{channel}", p.handleNotify)
	mux.HandleFunc("GET /startupz", p.handleStartupz)
	mux.HandleFunc("GET /readyz", p.handleReadyz)
	mux.HandleFunc("GET /healthz", p.handleHealthz)
	return mux
}

func (p *NotifyProxy) buildAdminMux() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /", p.handleAdminDashboard)
	mux.HandleFunc("GET /admin/status", p.handleAdminStatus)
	mux.HandleFunc("POST /admin/set-webhook", p.handleAdminSetWebhook)
	mux.HandleFunc("DELETE /admin/webhook", p.handleAdminDeleteWebhook)
	mux.HandleFunc("POST /admin/test", p.handleAdminTestWebhook)
	return adminSecurityMiddleware(mux)
}

func isLoopbackHost(hostHeader string) bool {
	hostHeader = strings.TrimSpace(hostHeader)
	if hostHeader == "" {
		return false
	}
	host := hostHeader
	if h, port, err := net.SplitHostPort(hostHeader); err == nil {
		if port == "" {
			return false
		}
		for _, r := range port {
			if r < '0' || r > '9' {
				return false
			}
		}
		host = h
	} else if strings.HasPrefix(hostHeader, "[") && strings.HasSuffix(hostHeader, "]") {
		host = hostHeader[1 : len(hostHeader)-1]
	}
	host = strings.ToLower(host)
	return host == "127.0.0.1" || host == "::1" || host == "localhost"
}

func adminSecurityMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Frame-Options", "DENY")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Cross-Origin-Resource-Policy", "same-origin")
		w.Header().Set("Cache-Control", "no-store")

		if !isLoopbackHost(r.Host) {
			writeJSON(w, http.StatusForbidden, map[string]string{"error": "forbidden host"})
			return
		}
		if sfs := strings.TrimSpace(r.Header.Get("Sec-Fetch-Site")); sfs != "" && sfs != "same-origin" && sfs != "none" {
			writeJSON(w, http.StatusForbidden, map[string]string{"error": "cross-site request blocked"})
			return
		}
		if origin := strings.TrimSpace(r.Header.Get("Origin")); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || (u.Scheme != "http" && u.Scheme != "https") || !isLoopbackHost(u.Host) || !strings.EqualFold(u.Host, strings.TrimSpace(r.Host)) {
				writeJSON(w, http.StatusForbidden, map[string]string{"error": "cross-origin request blocked"})
				return
			}
		}
		switch r.Method {
		case http.MethodPost, http.MethodDelete, http.MethodPut, http.MethodPatch:
			if r.Header.Get(adminCSRFHeader) != adminCSRFValue {
				writeJSON(w, http.StatusForbidden, map[string]string{"error": "missing admin csrf header"})
				return
			}
			if r.URL.Path == "/admin/set-webhook" {
				mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
				if err != nil || mediaType != "application/json" {
					writeJSON(w, http.StatusUnsupportedMediaType, map[string]string{"error": "Content-Type must be application/json"})
					return
				}
			}
		}
		next.ServeHTTP(w, r)
	})
}

func isStrictLoopbackAddr(addr string) bool {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return false
	}
	if host == "localhost" {
		return true
	}
	ip, err := netip.ParseAddr(host)
	if err != nil {
		return false
	}
	return ip.IsLoopback()
}

func wipeBytes(b []byte) {
	for i := range b {
		b[i] = 0
	}
}

func redactWebhookURLs(s string) string {
	for _, marker := range []string{"https://discord.com/api/webhooks/", "http://discord.com/api/webhooks/", "/api/webhooks/"} {
		for {
			idx := strings.Index(s, marker)
			if idx < 0 {
				break
			}
			end := idx + len(marker)
			for end < len(s) {
				c := s[end]
				if c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '"' || c == '\'' || c == '>' || c == ')' {
					break
				}
				end++
			}
			s = s[:idx] + "[REDACTED-WEBHOOK]" + s[end:]
		}
	}
	return s
}

func (p *NotifyProxy) granted(channel string, id *podid.Identity) bool {
	for _, g := range p.cfg.Grants {
		if g.Channel == channel && g.Namespace == id.Namespace && g.AppLabel == id.AppLabel {
			return true
		}
	}
	return false
}

func (p *NotifyProxy) webhookFor(ctx context.Context, channel string) (string, error) {
	p.mu.Lock()
	cs := p.channels[channel]
	var cached string
	var genBefore uint64
	if cs != nil {
		genBefore = cs.gen
		if len(cs.webhook) > 0 {
			cached = string(cs.webhook)
		}
	}
	p.mu.Unlock()
	if cached != "" {
		return cached, nil
	}
	if p.cfg.Vault == nil {
		return "", errors.New("no vault configured")
	}
	loaded, err := p.cfg.Vault.LoadWebhook(ctx, channel)
	if err != nil {
		return "", err
	}
	if loaded == "" {
		return "", errors.New("webhook not configured")
	}
	p.mu.Lock()
	if cs := p.channels[channel]; cs != nil && cs.gen == genBefore && len(cs.webhook) == 0 {
		cs.webhook = []byte(loaded)
		cs.lastError = ""
		p.mu.Unlock()
		return loaded, nil
	}
	if cs := p.channels[channel]; cs != nil && len(cs.webhook) > 0 {
		current := string(cs.webhook)
		p.mu.Unlock()
		return current, nil
	}
	p.mu.Unlock()
	return "", errors.New("webhook not configured")
}

func (p *NotifyProxy) setLastError(channel, errMsg string) {
	p.mu.Lock()
	if cs := p.channels[channel]; cs != nil {
		cs.lastError = redactWebhookURLs(errMsg)
	}
	p.mu.Unlock()
}

func (p *NotifyProxy) recordDelivery(channel string, ok bool, errMsg string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if cs := p.channels[channel]; cs != nil {
		if ok {
			cs.sent++
			cs.lastError = ""
		} else {
			cs.failed++
			cs.lastError = redactWebhookURLs(errMsg)
		}
	}
}

func (p *NotifyProxy) setCachedWebhook(channel, rawURL string) {
	p.mu.Lock()
	if cs := p.channels[channel]; cs != nil {
		wipeBytes(cs.webhook)
		cs.webhook = []byte(rawURL)
		cs.lastError = ""
		cs.gen++
	}
	p.mu.Unlock()
}

func (p *NotifyProxy) clearCachedWebhook(channel string) {
	p.mu.Lock()
	if cs := p.channels[channel]; cs != nil {
		wipeBytes(cs.webhook)
		cs.webhook = nil
		cs.lastError = ""
		cs.gen++
	}
	p.mu.Unlock()
}

func (p *NotifyProxy) channelExists(channel string) bool {
	p.mu.Lock()
	_, known := p.channels[channel]
	p.mu.Unlock()
	return known
}

func (p *NotifyProxy) handleNotify(w http.ResponseWriter, r *http.Request) {
	channel := r.PathValue("channel")
	if !p.channelExists(channel) {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "unknown channel"})
		return
	}

	var id *podid.Identity
	if v, ok := r.Context().Value(selfTestIdentityKey{}).(*podid.Identity); ok {
		id = v
	} else if p.cfg.Resolve != nil {
		if resolved, err := p.cfg.Resolve(r.Context(), podid.PeerIP(r.RemoteAddr)); err == nil {
			id = resolved
		}
	}
	if id == nil || !p.granted(channel, id) {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "caller is not granted for this channel"})
		return
	}

	r.Body = http.MaxBytesReader(w, r.Body, maxNotifyBodyBytes)
	var n Notification
	if err := json.NewDecoder(r.Body).Decode(&n); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid JSON body or body exceeds 2 MiB"})
		return
	}
	if err := n.Validate(); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}

	webhook, err := p.webhookFor(r.Context(), channel)
	if err != nil {
		p.setLastError(channel, err.Error())
		p.log.Warn("webhook unavailable", "channel", channel, "error", redactWebhookURLs(err.Error()))
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "channel webhook not configured"})
		return
	}
	if p.cfg.Send == nil {
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "delivery failed"})
		return
	}
	if err := p.cfg.Send(r.Context(), webhook, n); err != nil {
		p.recordDelivery(channel, false, err.Error())
		p.log.Warn("delivery failed", "channel", channel, "namespace", id.Namespace, "pod", id.PodName, "error", redactWebhookURLs(err.Error()))
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "delivery failed"})
		return
	}
	p.recordDelivery(channel, true, "")
	p.log.Info("notification delivered", "channel", channel, "namespace", id.Namespace, "pod", id.PodName, "severity", n.Severity)
	writeJSON(w, http.StatusAccepted, map[string]string{"status": "accepted"})
}

func validateWebhookURL(raw string) error {
	u, err := url.Parse(raw)
	if err != nil {
		return errors.New("url is not parseable")
	}
	if u.Scheme != "https" {
		return errors.New("url scheme must be https")
	}
	if u.Host != "discord.com" || u.User != nil {
		return errors.New("url host must be discord.com")
	}
	if !strings.HasPrefix(u.Path, "/api/webhooks/") {
		return errors.New("url path must start with /api/webhooks/")
	}
	return nil
}

func (p *NotifyProxy) handleAdminSetWebhook(w http.ResponseWriter, r *http.Request) {
	channel := r.URL.Query().Get("channel")
	if !p.channelExists(channel) {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "unknown channel"})
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxAdminBodyBytes)
	var body struct {
		URL string `json:"url"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid JSON body"})
		return
	}
	if err := validateWebhookURL(body.URL); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	if p.cfg.Vault == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "no vault configured"})
		return
	}
	if err := p.cfg.Vault.SaveWebhook(r.Context(), channel, body.URL); err != nil {
		detail := redactWebhookURLs(err.Error())
		p.setLastError(channel, detail)
		p.log.Warn("save webhook failed", "channel", channel, "error", detail)
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "failed to persist webhook", "detail": detail})
		return
	}
	p.setCachedWebhook(channel, body.URL)
	p.log.Info("webhook updated", "channel", channel)
	writeJSON(w, http.StatusOK, map[string]any{"channel": channel, "configured": true})
}

func (p *NotifyProxy) handleAdminDeleteWebhook(w http.ResponseWriter, r *http.Request) {
	channel := r.URL.Query().Get("channel")
	if !p.channelExists(channel) {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "unknown channel"})
		return
	}
	if p.cfg.Vault == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "no vault configured"})
		return
	}
	if err := p.cfg.Vault.DeleteWebhook(r.Context(), channel); err != nil {
		detail := redactWebhookURLs(err.Error())
		p.setLastError(channel, detail)
		p.log.Warn("delete webhook failed", "channel", channel, "error", detail)
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "failed to remove webhook", "detail": detail})
		return
	}
	p.clearCachedWebhook(channel)
	p.log.Info("webhook unregistered", "channel", channel)
	writeJSON(w, http.StatusOK, map[string]any{"channel": channel, "configured": false})
}

func (p *NotifyProxy) handleAdminTestWebhook(w http.ResponseWriter, r *http.Request) {
	channel := r.URL.Query().Get("channel")
	if !p.channelExists(channel) {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "unknown channel"})
		return
	}
	webhook, err := p.webhookFor(r.Context(), channel)
	if err != nil {
		detail := redactWebhookURLs(err.Error())
		p.setLastError(channel, detail)
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": detail})
		return
	}
	if p.cfg.Send == nil {
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "delivery failed"})
		return
	}
	n := Notification{
		Title:    "Test notification (" + channel + ")",
		Severity: "info",
		Fields: []Field{
			{Name: "channel", Value: channel},
			{Name: "source", Value: "vault-notify-proxy"},
		},
		Body: "Synthetic delivery check from vault-notify-proxy admin UI.",
	}
	if err := p.cfg.Send(r.Context(), webhook, n); err != nil {
		detail := redactWebhookURLs(err.Error())
		p.recordDelivery(channel, false, detail)
		p.log.Warn("test notification failed", "channel", channel, "error", detail)
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "delivery failed"})
		return
	}
	p.recordDelivery(channel, true, "")
	p.log.Info("test notification delivered", "channel", channel)
	writeJSON(w, http.StatusOK, map[string]string{"channel": channel, "status": "delivered"})
}

func (p *NotifyProxy) hydrateUncached(ctx context.Context) {
	type uncachedEntry struct {
		name string
		gen  uint64
	}
	p.mu.Lock()
	var uncached []uncachedEntry
	for name, cs := range p.channels {
		if len(cs.webhook) == 0 {
			uncached = append(uncached, uncachedEntry{name: name, gen: cs.gen})
		}
	}
	p.mu.Unlock()
	sort.Slice(uncached, func(i, j int) bool { return uncached[i].name < uncached[j].name })

	for _, entry := range uncached {
		loaded, err := p.cfg.Vault.LoadWebhook(ctx, entry.name)
		p.mu.Lock()
		cs := p.channels[entry.name]
		if cs != nil && cs.gen == entry.gen {
			if err != nil {
				cs.lastError = redactWebhookURLs(err.Error())
			} else {
				cs.lastError = ""
				if loaded != "" && len(cs.webhook) == 0 {
					cs.webhook = []byte(loaded)
				}
			}
		}
		p.mu.Unlock()
	}
}

func (p *NotifyProxy) handleAdminStatus(w http.ResponseWriter, r *http.Request) {
	authStatus := "unconfigured"
	authErr := ""
	if p.cfg.Vault != nil {
		if err := p.cfg.Vault.CheckAuth(r.Context()); err != nil {
			authStatus = "error"
			authErr = redactWebhookURLs(err.Error())
		} else {
			authStatus = "ok"
			p.hydrateUncached(r.Context())
		}
	}

	type row struct {
		Channel    string   `json:"channel"`
		Configured bool     `json:"configured"`
		Grants     []string `json:"grants"`
		Sent       int      `json:"sent"`
		Failed     int      `json:"failed"`
		LastError  string   `json:"last_error"`
	}
	type response struct {
		OpenBaoAuth  string `json:"openbao_auth"`
		OpenBaoError string `json:"openbao_error"`
		Channels     []row  `json:"channels"`
	}

	p.mu.Lock()
	rows := make([]row, 0, len(p.channels))
	for name, cs := range p.channels {
		grants := append([]string(nil), cs.grants...)
		if grants == nil {
			grants = []string{}
		}
		rows = append(rows, row{
			Channel:    name,
			Configured: len(cs.webhook) > 0,
			Grants:     grants,
			Sent:       cs.sent,
			Failed:     cs.failed,
			LastError:  cs.lastError,
		})
	}
	p.mu.Unlock()
	sort.Slice(rows, func(i, j int) bool { return rows[i].Channel < rows[j].Channel })
	writeJSON(w, http.StatusOK, response{
		OpenBaoAuth:  authStatus,
		OpenBaoError: authErr,
		Channels:     rows,
	})
}

func (p *NotifyProxy) RunStartupSelfTest() error {
	p.selfTestMu.Lock()
	defer p.selfTestMu.Unlock()

	if !isStrictLoopbackAddr(p.cfg.AdminAddr) {
		return fmt.Errorf("admin listener address %q is not strictly loopback (127.0.0.1)", p.cfg.AdminAddr)
	}

	for _, probe := range []struct{ method, path string }{
		{http.MethodGet, "/"},
		{http.MethodGet, "/admin/status"},
		{http.MethodPost, "/admin/set-webhook?channel=errors"},
		{http.MethodDelete, "/admin/webhook?channel=errors"},
		{http.MethodPost, "/admin/test?channel=errors"},
	} {
		rec := httptest.NewRecorder()
		p.dataMux.ServeHTTP(rec, httptest.NewRequest(probe.method, probe.path, nil))
		if rec.Code != http.StatusNotFound {
			return fmt.Errorf("vulnerability detected: DataMux (:8080) responded with %d instead of 404 on %s %s", rec.Code, probe.method, probe.path)
		}
	}

	ungranted := &podid.Identity{Namespace: selfTestNamespace, PodName: selfTestAppLabel, AppLabel: selfTestAppLabel}
	p.mu.Lock()
	channels := make([]string, 0, len(p.channels))
	for name := range p.channels {
		channels = append(channels, name)
	}
	p.mu.Unlock()
	sort.Strings(channels)
	for _, ch := range channels {
		req := httptest.NewRequest(http.MethodPost, "/v1/notify/"+ch, strings.NewReader(`{}`))
		req = req.WithContext(context.WithValue(req.Context(), selfTestIdentityKey{}, ungranted))
		rec := httptest.NewRecorder()
		p.dataMux.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			return fmt.Errorf("vulnerability detected: ungranted caller was not rejected with 403 on channel %q (got %d)", ch, rec.Code)
		}
	}

	if !p.preloaded && p.cfg.Vault != nil {
		p.preloaded = true
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		for _, ch := range channels {
			if _, err := p.webhookFor(ctx, ch); err != nil {
				p.log.Warn("webhook preload failed", "channel", ch, "error", redactWebhookURLs(err.Error()))
			}
		}
		cancel()
	}

	p.mu.Lock()
	p.startupPassed = true
	p.mu.Unlock()
	return nil
}

func (p *NotifyProxy) handleStartupz(w http.ResponseWriter, r *http.Request) {
	if err := p.RunStartupSelfTest(); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"status": "FAILED", "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{
		"status": "OK",
		"checks": "3/3 passed (loopback-socket, route-isolation, ungranted-caller-block)",
	})
}

func (p *NotifyProxy) handleReadyz(w http.ResponseWriter, r *http.Request) {
	if !isStrictLoopbackAddr(p.cfg.AdminAddr) {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "admin listener not loopback"})
		return
	}
	p.mu.Lock()
	passed := p.startupPassed
	p.mu.Unlock()
	if !passed {
		if err := p.RunStartupSelfTest(); err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": err.Error()})
			return
		}
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "READY"})
}

func (p *NotifyProxy) handleHealthz(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ALIVE"})
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}
