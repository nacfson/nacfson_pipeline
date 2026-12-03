package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"nacfson_pipeline/services/vault-proxies/internal/podid"
)

const testWebhookURL = "https://discord.com/api/webhooks/123/SECRET-TOKEN"

const testGrants = "errors:observability:error-detector,ai-debug:observability:error-investigator"

const validNotification = `{"title":"boom","severity":"error","fields":[{"name":"ns","value":"proj-pn"}],"body":"stack"}`

type fakeVault struct {
	mu      sync.Mutex
	urls    map[string]string
	loads   int
	authErr error
	err     error
	onLoad  func(channel string)
}

func (f *fakeVault) CheckAuth(ctx context.Context) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.authErr
}

func (f *fakeVault) LoadWebhook(ctx context.Context, channel string) (string, error) {
	f.mu.Lock()
	onLoad := f.onLoad
	err := f.err
	val := f.urls[channel]
	f.loads++
	f.mu.Unlock()
	if onLoad != nil {
		onLoad(channel)
	}
	if err != nil {
		return "", err
	}
	return val, nil
}

func (f *fakeVault) SaveWebhook(ctx context.Context, channel, url string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.err != nil {
		return f.err
	}
	if f.urls == nil {
		f.urls = map[string]string{}
	}
	f.urls[channel] = url
	return nil
}

func (f *fakeVault) DeleteWebhook(ctx context.Context, channel string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.err != nil {
		return f.err
	}
	delete(f.urls, channel)
	return nil
}

type sendRecorder struct {
	mu    sync.Mutex
	urls  []string
	notes []Notification
	err   error
}

func (s *sendRecorder) send(ctx context.Context, url string, n Notification) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.urls = append(s.urls, url)
	s.notes = append(s.notes, n)
	return s.err
}

func (s *sendRecorder) calls() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.urls)
}

func identityResolver(ns, app string) func(context.Context, string) (*podid.Identity, error) {
	return func(ctx context.Context, ip string) (*podid.Identity, error) {
		return &podid.Identity{Namespace: ns, PodName: app + "-1", AppLabel: app}, nil
	}
}

func newTestProxy(t *testing.T, ns, app string) (*NotifyProxy, *fakeVault, *sendRecorder) {
	t.Helper()
	grants, err := ParseGrants(testGrants)
	if err != nil {
		t.Fatal(err)
	}
	v := &fakeVault{urls: map[string]string{"errors": testWebhookURL, "ai-debug": testWebhookURL}}
	s := &sendRecorder{}
	p := NewNotifyProxy(NotifyProxyConfig{
		DataAddr:  "0.0.0.0:8080",
		AdminAddr: "127.0.0.1:8081",
		Grants:    grants,
		Resolve:   identityResolver(ns, app),
		Vault:     v,
		Send:      s.send,
	})
	return p, v, s
}

func newAdminRequest(method, target, body string) *http.Request {
	var r *http.Request
	if body != "" {
		r = httptest.NewRequest(method, target, strings.NewReader(body))
	} else {
		r = httptest.NewRequest(method, target, nil)
	}
	r.Host = "127.0.0.1:8081"
	r.Header.Set(adminCSRFHeader, adminCSRFValue)
	if method == http.MethodPost {
		r.Header.Set("Content-Type", "application/json")
	}
	return r
}

func postNotify(h http.Handler, channel, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/notify/"+channel, strings.NewReader(body))
	req.RemoteAddr = "10.42.0.9:40000"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestParseGrants(t *testing.T) {
	g, err := ParseGrants(testGrants)
	if err != nil {
		t.Fatal(err)
	}
	if len(g) != 2 || g[0] != (Grant{"errors", "observability", "error-detector"}) || g[1].Channel != "ai-debug" {
		t.Fatalf("unexpected grants: %+v", g)
	}
	if g, err := ParseGrants("  "); err != nil || len(g) != 0 {
		t.Fatalf("empty spec should yield no grants, got %+v, %v", g, err)
	}
	for _, bad := range []string{"errors", "errors:ns", "errors:ns:app:x", ":ns:app", "errors::app", "errors:ns:", "Bad/Chan:ns:app", "a:b:c,,"} {
		if _, err := ParseGrants(bad); err == nil {
			t.Errorf("ParseGrants(%q) should fail", bad)
		}
	}
}

func TestGrantedPodDelivers(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	rec := postNotify(p.DataMux(), "errors", validNotification)
	if rec.Code != http.StatusAccepted {
		t.Fatalf("want 202, got %d: %s", rec.Code, rec.Body.String())
	}
	if s.calls() != 1 || s.urls[0] != testWebhookURL || s.notes[0].Title != "boom" {
		t.Fatalf("unexpected send calls: %+v", s.urls)
	}
}

func TestUngrantedPodRejected(t *testing.T) {
	p, _, s := newTestProxy(t, "proj-pn", "pn-backend")
	rec := postNotify(p.DataMux(), "errors", validNotification)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("want 403, got %d", rec.Code)
	}
	if s.calls() != 0 {
		t.Fatal("Send must not be called for an ungranted pod")
	}
}

func TestWrongChannelForCallerRejected(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	rec := postNotify(p.DataMux(), "ai-debug", validNotification)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("want 403, got %d", rec.Code)
	}
	if s.calls() != 0 {
		t.Fatal("Send must not be called")
	}
}

func TestResolveFailureRejected(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	p.cfg.Resolve = func(ctx context.Context, ip string) (*podid.Identity, error) {
		return nil, errors.New("no such pod")
	}
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusForbidden {
		t.Fatalf("want 403, got %d", rec.Code)
	}
	if s.calls() != 0 {
		t.Fatal("Send must not be called")
	}
}

func TestUnknownChannel404(t *testing.T) {
	p, _, _ := newTestProxy(t, "observability", "error-detector")
	if rec := postNotify(p.DataMux(), "nope", validNotification); rec.Code != http.StatusNotFound {
		t.Fatalf("want 404, got %d", rec.Code)
	}
}

func TestInvalidBodyRejected(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	for name, body := range map[string]string{
		"not json":     `{`,
		"no title":     `{"severity":"error"}`,
		"bad severity": `{"title":"x","severity":"loud"}`,
		"oversize":     `{"title":"x","severity":"error","body":"` + strings.Repeat("a", 3<<20) + `"}`,
	} {
		if rec := postNotify(p.DataMux(), "errors", body); rec.Code != http.StatusBadRequest {
			t.Errorf("%s: want 400, got %d", name, rec.Code)
		}
	}
	if s.calls() != 0 {
		t.Fatal("Send must not be called for invalid bodies")
	}
}

func TestWebhookNotConfigured503(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	v.urls = map[string]string{}
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("want 503, got %d", rec.Code)
	}
	v.err = errors.New("openbao down")
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("want 503 on load error, got %d", rec.Code)
	}
	if s.calls() != 0 {
		t.Fatal("Send must not be called")
	}
}

func TestDeliveryFailure502(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	s.err = errors.New("discord webhook returned status 400")
	rec := postNotify(p.DataMux(), "errors", validNotification)
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("want 502, got %d", rec.Code)
	}
	if strings.Contains(rec.Body.String(), "discord") {
		t.Fatalf("502 body must stay destination-neutral: %s", rec.Body.String())
	}
}

func TestWebhookCachedAfterFirstLoad(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	for i := 0; i < 3; i++ {
		if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusAccepted {
			t.Fatalf("want 202, got %d", rec.Code)
		}
	}
	if v.loads != 1 || s.calls() != 3 {
		t.Fatalf("loads=%d sends=%d, want 1 and 3", v.loads, s.calls())
	}
}

func TestAdminRoutesAbsentOnDataMux(t *testing.T) {
	p, _, _ := newTestProxy(t, "observability", "error-detector")
	for _, tc := range []struct{ method, path string }{
		{http.MethodGet, "/"},
		{http.MethodGet, "/admin/status"},
		{http.MethodPost, "/admin/set-webhook?channel=errors"},
		{http.MethodDelete, "/admin/webhook?channel=errors"},
		{http.MethodPost, "/admin/test?channel=errors"},
	} {
		rec := httptest.NewRecorder()
		p.DataMux().ServeHTTP(rec, httptest.NewRequest(tc.method, tc.path, strings.NewReader(`{}`)))
		if rec.Code != http.StatusNotFound {
			t.Errorf("%s %s on DataMux: want 404, got %d", tc.method, tc.path, rec.Code)
		}
	}
}

func setWebhook(p *NotifyProxy, channel, url string) *httptest.ResponseRecorder {
	body, _ := json.Marshal(map[string]string{"url": url})
	req := newAdminRequest(http.MethodPost, "/admin/set-webhook?channel="+channel, string(body))
	rec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec, req)
	return rec
}

func TestSetWebhookRejectsNonDiscordHost(t *testing.T) {
	p, v, _ := newTestProxy(t, "observability", "error-detector")
	for _, u := range []string{
		"https://evil.example/x",
		"https://evil.example/api/webhooks/1/x",
		"https://discord.com.evil.example/api/webhooks/1/x",
		"https://user@evil.example/api/webhooks/1/x",
		"http://discord.com/api/webhooks/1/x",
		"https://discord.com/other/path",
		"https://discordapp.com/api/webhooks/1/x",
		"not a url",
		"",
	} {
		if rec := setWebhook(p, "errors", u); rec.Code != http.StatusBadRequest {
			t.Errorf("url %q: want 400, got %d", u, rec.Code)
		}
	}
	if v.urls["errors"] != testWebhookURL {
		t.Fatal("rejected URL must not be stored")
	}
}

func TestSetWebhookStoresAndUpdatesCache(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	newURL := "https://discord.com/api/webhooks/999/NEW-SECRET"
	rec := setWebhook(p, "errors", newURL)
	if rec.Code != http.StatusOK {
		t.Fatalf("want 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "NEW-SECRET") {
		t.Fatal("set-webhook must not echo the URL")
	}
	if v.urls["errors"] != newURL {
		t.Fatal("URL not saved to vault")
	}
	postNotify(p.DataMux(), "errors", validNotification)
	if s.calls() != 1 || s.urls[0] != newURL {
		t.Fatalf("send should use the cached new URL, got %v", s.urls)
	}
	if v.loads != 0 {
		t.Fatalf("cache should be populated by SaveWebhook, loads=%d", v.loads)
	}
}

func TestSetWebhookUnknownChannelAndVaultFailure(t *testing.T) {
	p, v, _ := newTestProxy(t, "observability", "error-detector")
	if rec := setWebhook(p, "nope", testWebhookURL); rec.Code != http.StatusNotFound {
		t.Fatalf("unknown channel: want 404, got %d", rec.Code)
	}
	v.err = errors.New("openbao down")
	if rec := setWebhook(p, "errors", "https://discord.com/api/webhooks/5/x"); rec.Code != http.StatusBadGateway {
		t.Fatalf("vault failure: want 502, got %d", rec.Code)
	}
}

func TestDeleteWebhookRemovesFromVaultAndWipesCache(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusAccepted {
		t.Fatalf("precondition notify want 202, got %d", rec.Code)
	}

	req := newAdminRequest(http.MethodDelete, "/admin/webhook?channel=errors", "")
	rec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("delete want 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if _, ok := v.urls["errors"]; ok {
		t.Fatal("webhook still present in vault after delete")
	}
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("notify after delete want 503, got %d", rec.Code)
	}
	if s.calls() != 1 {
		t.Fatalf("send must not be called after unregister, got %d calls", s.calls())
	}

	rec2 := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec2, newAdminRequest(http.MethodDelete, "/admin/webhook?channel=errors", ""))
	if rec2.Code != http.StatusOK {
		t.Fatalf("idempotent delete want 200, got %d", rec2.Code)
	}

	recUnknown := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recUnknown, newAdminRequest(http.MethodDelete, "/admin/webhook?channel=nope", ""))
	if recUnknown.Code != http.StatusNotFound {
		t.Fatalf("unknown delete want 404, got %d", recUnknown.Code)
	}

	v.err = errors.New("openbao k8s login status 403")
	recErr := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recErr, newAdminRequest(http.MethodDelete, "/admin/webhook?channel=errors", ""))
	if recErr.Code != http.StatusBadGateway {
		t.Fatalf("vault error delete want 502, got %d", recErr.Code)
	}
}

func TestAdminTestWebhookDeliversAndCounts(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")

	rec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec, newAdminRequest(http.MethodPost, "/admin/test?channel=errors", ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("test ping want 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "SECRET-TOKEN") {
		t.Fatal("test ping response leaked webhook URL")
	}
	if s.calls() != 1 || s.notes[0].Severity != "info" {
		t.Fatalf("unexpected test notification: calls=%d notes=%+v", s.calls(), s.notes)
	}

	s.err = errors.New("discord returned 500")
	recFail := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recFail, newAdminRequest(http.MethodPost, "/admin/test?channel=errors", ""))
	if recFail.Code != http.StatusBadGateway {
		t.Fatalf("failed test ping want 502, got %d", recFail.Code)
	}
	if strings.Contains(recFail.Body.String(), "discord") {
		t.Fatalf("502 body must stay destination-neutral: %s", recFail.Body.String())
	}
	s.err = nil

	p2, v2, _ := newTestProxy(t, "observability", "error-detector")
	v2.urls = map[string]string{}
	recUnconf := httptest.NewRecorder()
	p2.AdminMux().ServeHTTP(recUnconf, newAdminRequest(http.MethodPost, "/admin/test?channel=errors", ""))
	if recUnconf.Code != http.StatusServiceUnavailable {
		t.Fatalf("unconfigured test ping want 503, got %d", recUnconf.Code)
	}

	recUnknown := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recUnknown, newAdminRequest(http.MethodPost, "/admin/test?channel=nope", ""))
	if recUnknown.Code != http.StatusNotFound {
		t.Fatalf("unknown channel test ping want 404, got %d", recUnknown.Code)
	}
}

func TestStatusNeverLeaksURL(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	postNotify(p.DataMux(), "errors", validNotification)
	s.err = errors.New("failed calling " + testWebhookURL)
	postNotify(p.DataMux(), "errors", validNotification)

	rec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec, newAdminRequest(http.MethodGet, "/admin/status", ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("want 200, got %d", rec.Code)
	}
	raw := rec.Body.String()
	for _, leak := range []string{"SECRET-TOKEN", "discord.com", "api/webhooks"} {
		if strings.Contains(raw, leak) {
			t.Fatalf("status leaked %q: %s", leak, raw)
		}
	}
	var payload struct {
		OpenBaoAuth  string `json:"openbao_auth"`
		OpenBaoError string `json:"openbao_error"`
		Channels     []struct {
			Channel    string   `json:"channel"`
			Configured bool     `json:"configured"`
			Grants     []string `json:"grants"`
			Sent       int      `json:"sent"`
			Failed     int      `json:"failed"`
			LastError  string   `json:"last_error"`
		} `json:"channels"`
	}
	if err := json.Unmarshal([]byte(raw), &payload); err != nil {
		t.Fatalf("status must decode JSON object: %v: %s", err, raw)
	}
	if payload.OpenBaoAuth != "ok" || payload.OpenBaoError != "" {
		t.Fatalf("unexpected openbao auth status: %+v", payload)
	}
	if len(payload.Channels) != 2 {
		t.Fatalf("want 2 channels, got %+v", payload.Channels)
	}
	for _, r := range payload.Channels {
		if r.Channel == "errors" && (!r.Configured || r.Sent != 1 || r.Failed != 1 || !strings.Contains(r.LastError, "[REDACTED-WEBHOOK]")) {
			t.Fatalf("unexpected errors row: %+v", r)
		}
		if r.Channel == "ai-debug" && (!r.Configured || r.Sent != 0 || r.Failed != 0) {
			t.Fatalf("unexpected ai-debug row: %+v", r)
		}
	}
}

func TestAdminStatusReportsAuthErrorAndHydratesUncachedChannels(t *testing.T) {
	p, v, _ := newTestProxy(t, "observability", "error-detector")
	v.authErr = errors.New("openbao k8s login status 403")

	recErr := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recErr, newAdminRequest(http.MethodGet, "/admin/status", ""))
	if recErr.Code != http.StatusOK {
		t.Fatalf("want 200, got %d", recErr.Code)
	}
	var errResp struct {
		OpenBaoAuth  string `json:"openbao_auth"`
		OpenBaoError string `json:"openbao_error"`
		Channels     []struct {
			Channel    string `json:"channel"`
			Configured bool   `json:"configured"`
		} `json:"channels"`
	}
	if err := json.Unmarshal(recErr.Body.Bytes(), &errResp); err != nil {
		t.Fatal(err)
	}
	if errResp.OpenBaoAuth != "error" || !strings.Contains(errResp.OpenBaoError, "403") {
		t.Fatalf("expected openbao auth error details, got %+v", errResp)
	}
	for _, ch := range errResp.Channels {
		if ch.Configured {
			t.Fatalf("expected unconfigured before hydration while auth broken, got %+v", ch)
		}
	}

	v.authErr = nil
	recOK := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recOK, newAdminRequest(http.MethodGet, "/admin/status", ""))
	if err := json.Unmarshal(recOK.Body.Bytes(), &errResp); err != nil {
		t.Fatal(err)
	}
	if errResp.OpenBaoAuth != "ok" {
		t.Fatalf("want ok after auth fixed, got %+v", errResp)
	}
	for _, ch := range errResp.Channels {
		if !ch.Configured {
			t.Fatalf("expected channel %q to auto-hydrate on status check", ch.Channel)
		}
	}
}

func TestAdminDashboardLoopbackOnlyAndNoSecrets(t *testing.T) {
	p, _, _ := newTestProxy(t, "observability", "error-detector")

	recAdmin := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recAdmin, newAdminRequest(http.MethodGet, "/", ""))
	if recAdmin.Code != http.StatusOK {
		t.Fatalf("AdminMux GET / want 200, got %d", recAdmin.Code)
	}
	if ct := recAdmin.Header().Get("Content-Type"); !strings.Contains(ct, "text/html") {
		t.Fatalf("want text/html Content-Type, got %q", ct)
	}
	body := recAdmin.Body.String()
	if strings.Contains(body, "SECRET-TOKEN") {
		t.Fatal("dashboard leaked secret token")
	}
	for _, action := range []string{"/admin/set-webhook", "/admin/webhook", "/admin/test", "/admin/status", "X-Requested-With"} {
		if !strings.Contains(body, action) {
			t.Errorf("dashboard missing %s wiring", action)
		}
	}

	recUnknown := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recUnknown, newAdminRequest(http.MethodGet, "/unknown", ""))
	if recUnknown.Code != http.StatusNotFound {
		t.Fatalf("AdminMux GET /unknown want 404, got %d", recUnknown.Code)
	}

	recData := httptest.NewRecorder()
	p.DataMux().ServeHTTP(recData, httptest.NewRequest(http.MethodGet, "/", nil))
	if recData.Code != http.StatusNotFound {
		t.Fatalf("DataMux GET / want 404, got %d", recData.Code)
	}
}

func TestAdminMuxRejectsNonLoopbackHost(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	for _, tc := range []struct {
		method, path, body string
	}{
		{http.MethodGet, "/", ""},
		{http.MethodGet, "/admin/status", ""},
		{http.MethodPost, "/admin/set-webhook?channel=errors", `{"url":"https://discord.com/api/webhooks/1/x"}`},
		{http.MethodDelete, "/admin/webhook?channel=errors", ""},
		{http.MethodPost, "/admin/test?channel=errors", ""},
	} {
		req := newAdminRequest(tc.method, tc.path, tc.body)
		req.Host = "evil.example:18082"
		rec := httptest.NewRecorder()
		p.AdminMux().ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Errorf("%s %s with Host evil.example: want 403, got %d", tc.method, tc.path, rec.Code)
		}
	}
	if v.urls["errors"] != testWebhookURL || s.calls() != 0 {
		t.Fatal("DNS rebinding attempt mutated state or delivered")
	}
}

func TestAdminMuxRejectsCrossOriginAndMissingCSRF(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")

	reqOrigin := newAdminRequest(http.MethodPost, "/admin/set-webhook?channel=errors", `{"url":"https://discord.com/api/webhooks/9/ATTACKER"}`)
	reqOrigin.Header.Set("Origin", "https://evil.example")
	recOrigin := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recOrigin, reqOrigin)
	if recOrigin.Code != http.StatusForbidden {
		t.Fatalf("cross-origin POST want 403, got %d", recOrigin.Code)
	}

	reqPort := newAdminRequest(http.MethodPost, "/admin/set-webhook?channel=errors", `{"url":"https://discord.com/api/webhooks/9/ATTACKER"}`)
	reqPort.Header.Set("Origin", "http://127.0.0.1:9999")
	recPort := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recPort, reqPort)
	if recPort.Code != http.StatusForbidden {
		t.Fatalf("mismatched-port Origin want 403, got %d", recPort.Code)
	}

	reqFetchSite := newAdminRequest(http.MethodGet, "/admin/status", "")
	reqFetchSite.Header.Set("Sec-Fetch-Site", "cross-site")
	recFetchSite := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recFetchSite, reqFetchSite)
	if recFetchSite.Code != http.StatusForbidden {
		t.Fatalf("cross-site Sec-Fetch-Site want 403, got %d", recFetchSite.Code)
	}

	for _, tc := range []struct{ method, path, body string }{
		{http.MethodPost, "/admin/set-webhook?channel=errors", `{"url":"https://discord.com/api/webhooks/9/ATTACKER"}`},
		{http.MethodDelete, "/admin/webhook?channel=errors", ""},
		{http.MethodPost, "/admin/test?channel=errors", ""},
	} {
		reqNoCSRF := newAdminRequest(tc.method, tc.path, tc.body)
		reqNoCSRF.Header.Del(adminCSRFHeader)
		recNoCSRF := httptest.NewRecorder()
		p.AdminMux().ServeHTTP(recNoCSRF, reqNoCSRF)
		if recNoCSRF.Code != http.StatusForbidden {
			t.Errorf("%s %s missing CSRF header: want 403, got %d", tc.method, tc.path, recNoCSRF.Code)
		}
	}

	reqPlain := newAdminRequest(http.MethodPost, "/admin/set-webhook?channel=errors", `{"url":"https://discord.com/api/webhooks/9/ATTACKER"}`)
	reqPlain.Header.Set("Content-Type", "text/plain")
	recPlain := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(recPlain, reqPlain)
	if recPlain.Code != http.StatusUnsupportedMediaType {
		t.Fatalf("text/plain set-webhook want 415, got %d", recPlain.Code)
	}

	if v.urls["errors"] != testWebhookURL || s.calls() != 0 {
		t.Fatal("blocked requests mutated state or triggered delivery")
	}
}

func TestAdminSecurityHeadersPresent(t *testing.T) {
	p, _, _ := newTestProxy(t, "observability", "error-detector")
	for _, path := range []string{"/", "/admin/status"} {
		rec := httptest.NewRecorder()
		p.AdminMux().ServeHTTP(rec, newAdminRequest(http.MethodGet, path, ""))
		if rec.Header().Get("X-Frame-Options") != "DENY" {
			t.Errorf("%s missing X-Frame-Options: DENY", path)
		}
		if !strings.Contains(rec.Header().Get("Content-Security-Policy"), "frame-ancestors 'none'") {
			t.Errorf("%s missing CSP frame-ancestors 'none'", path)
		}
		if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
			t.Errorf("%s missing X-Content-Type-Options: nosniff", path)
		}
		if rec.Header().Get("Cross-Origin-Resource-Policy") != "same-origin" {
			t.Errorf("%s missing CORP same-origin", path)
		}
		if rec.Header().Get("Cache-Control") != "no-store" {
			t.Errorf("%s missing Cache-Control: no-store", path)
		}
	}
}

func TestDeleteDuringInFlightLoadDoesNotResurrectWebhook(t *testing.T) {
	p, v, s := newTestProxy(t, "observability", "error-detector")
	loadStarted := make(chan struct{})
	releaseLoad := make(chan struct{})
	v.onLoad = func(ch string) {
		if ch == "errors" {
			close(loadStarted)
			<-releaseLoad
		}
	}

	notifyDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		notifyDone <- postNotify(p.DataMux(), "errors", validNotification)
	}()

	<-loadStarted
	delRec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(delRec, newAdminRequest(http.MethodDelete, "/admin/webhook?channel=errors", ""))
	if delRec.Code != http.StatusOK {
		t.Fatalf("delete want 200, got %d", delRec.Code)
	}
	v.onLoad = nil
	close(releaseLoad)

	notifyRec := <-notifyDone
	if notifyRec.Code != http.StatusServiceUnavailable {
		t.Fatalf("in-flight notify across delete want 503, got %d", notifyRec.Code)
	}
	if s.calls() != 0 {
		t.Fatalf("deleted webhook must never be sent to, got %d calls", s.calls())
	}
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("subsequent notify after delete want 503 (resurrected cache bug), got %d", rec.Code)
	}
}

func TestHydrateClearsStaleErrorWhenAuthRecoversOnUnconfiguredChannel(t *testing.T) {
	p, v, _ := newTestProxy(t, "observability", "error-detector")
	v.urls = map[string]string{}
	v.err = errors.New("openbao k8s login status 403")
	if rec := postNotify(p.DataMux(), "errors", validNotification); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("want 503, got %d", rec.Code)
	}

	v.err = nil
	rec := httptest.NewRecorder()
	p.AdminMux().ServeHTTP(rec, newAdminRequest(http.MethodGet, "/admin/status", ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("want 200, got %d", rec.Code)
	}
	var resp struct {
		OpenBaoAuth string `json:"openbao_auth"`
		Channels    []struct {
			Channel    string `json:"channel"`
			Configured bool   `json:"configured"`
			LastError  string `json:"last_error"`
		} `json:"channels"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp.OpenBaoAuth != "ok" {
		t.Fatalf("want openbao_auth ok, got %+v", resp)
	}
	for _, ch := range resp.Channels {
		if ch.Configured || ch.LastError != "" {
			t.Fatalf("expected unconfigured channel with cleared last_error, got %+v", ch)
		}
	}
}

func TestStartupSelfTestPassesAndProbes(t *testing.T) {
	p, _, s := newTestProxy(t, "observability", "error-detector")
	for _, path := range []string{"/startupz", "/readyz", "/healthz"} {
		rec := httptest.NewRecorder()
		p.DataMux().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: want 200, got %d: %s", path, rec.Code, rec.Body.String())
		}
	}
	if s.calls() != 0 {
		t.Fatal("self-test must make zero Send calls")
	}
	if err := p.RunStartupSelfTest(); err != nil {
		t.Fatal(err)
	}
}

func TestStartupSelfTestFailsOnNonLoopbackAdmin(t *testing.T) {
	p := NewNotifyProxy(NotifyProxyConfig{DataAddr: "0.0.0.0:8080", AdminAddr: "0.0.0.0:8081"})
	for _, path := range []string{"/startupz", "/readyz"} {
		rec := httptest.NewRecorder()
		p.DataMux().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusInternalServerError {
			t.Fatalf("%s: want 500, got %d", path, rec.Code)
		}
	}
}

func TestReadyzDoesNotDependOnVault(t *testing.T) {
	p, v, _ := newTestProxy(t, "observability", "error-detector")
	v.err = errors.New("openbao down")
	rec := httptest.NewRecorder()
	p.DataMux().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("want 200 with vault down, got %d: %s", rec.Code, rec.Body.String())
	}
}

func TestIsStrictLoopbackAddr(t *testing.T) {
	for addr, want := range map[string]bool{
		"127.0.0.1:8081": true, "localhost:8081": true, "[::1]:8081": true,
		"0.0.0.0:8081": false, ":8081": false, "10.0.0.1:8081": false, "garbage": false,
	} {
		if got := isStrictLoopbackAddr(addr); got != want {
			t.Errorf("isStrictLoopbackAddr(%q)=%v want %v", addr, got, want)
		}
	}
}
