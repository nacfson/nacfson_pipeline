package web

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"nacfson_pipeline/services/status-page/internal/kube"
	"nacfson_pipeline/services/status-page/internal/status"
	"nacfson_pipeline/services/status-page/internal/store"
)

type fakeProvider struct {
	mu       sync.RWMutex
	ready    bool
	snapshot status.PublicSnapshot
}

func (f *fakeProvider) Snapshot(now time.Time) status.PublicSnapshot {
	f.mu.RLock()
	defer f.mu.RUnlock()
	cp := f.snapshot
	cp.GeneratedAt = now.UTC()
	for i := range cp.Incidents {
		if cp.Incidents[i].Status == status.IncidentOpen {
			cp.Incidents[i].EndedAt = nil
			cp.Incidents[i].DurationSeconds = int64(now.UTC().Sub(cp.Incidents[i].StartedAt).Seconds())
		}
	}
	return cp
}

func (f *fakeProvider) Ready() bool {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return f.ready
}

type lockTrackingWriter struct {
	http.ResponseWriter
	mu         *sync.RWMutex
	sawLocked  bool
	wroteBytes bool
}

func (w *lockTrackingWriter) Write(b []byte) (int, error) {
	w.wroteBytes = true
	if !w.mu.TryLock() {
		w.sawLocked = true
	} else {
		w.mu.Unlock()
	}
	return w.ResponseWriter.Write(b)
}

type lockCheckingProvider struct {
	mu    sync.RWMutex
	ready bool
	snap  status.PublicSnapshot
}

func (l *lockCheckingProvider) Snapshot(now time.Time) status.PublicSnapshot {
	l.mu.RLock()
	defer l.mu.RUnlock()
	return l.snap
}

func (l *lockCheckingProvider) Ready() bool {
	l.mu.RLock()
	defer l.mu.RUnlock()
	return l.ready
}

func sampleSnapshot() status.PublicSnapshot {
	tSample := time.Now().UTC().Add(-15 * time.Second)
	tIncStart := time.Now().UTC().Add(-90 * time.Second)
	pct100 := 100.0
	days := make([]status.PublicDay, 90)
	for i := range days {
		days[i] = status.PublicDay{
			Date:      time.Now().UTC().AddDate(0, 0, -(89 - i)).Format("2006-01-02"),
			Status:    status.DayStatusOperational,
			UptimePct: &pct100,
		}
	}
	return status.PublicSnapshot{
		Status:       status.StatePartialOutage,
		Stale:        false,
		GeneratedAt:  time.Now().UTC(),
		LastSampleAt: &tSample,
		WindowDays:   90,
		Projects: []status.PublicProject{
			{ID: "proj-pn", Name: "Project PN", URL: "https://pn.nacfson.cloud", Status: status.StatePartialOutage, Uptime90Pct: &pct100, Days: days},
			{ID: "proj-health", Name: "Health", URL: "https://health.nacfson.cloud", Status: status.StateOperational, Uptime90Pct: &pct100, Days: days},
			{ID: "proj-blog", Name: "Blog", URL: "https://blog.nacfson.cloud", Status: status.StateOperational, Uptime90Pct: &pct100, Days: days},
		},
		Incidents: []status.PublicIncident{
			{
				ID:          "inc-live-1",
				ProjectID:   "proj-pn",
				ProjectName: "Project PN",
				Status:      status.IncidentOpen,
				Severity:    status.StateMajorOutage,
				StartedAt:   tIncStart,
			},
		},
	}
}

func TestServer_EndpointsHeadersAndMethodDiscipline(t *testing.T) {
	prov := &fakeProvider{ready: false, snapshot: sampleSnapshot()}
	h, err := NewHandler(prov)
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}

	reqReady503 := httptest.NewRequest(http.MethodGet, "/readyz", nil)
	recReady503 := httptest.NewRecorder()
	h.ServeHTTP(recReady503, reqReady503)
	if recReady503.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when not ready, got %d", recReady503.Code)
	}

	prov.mu.Lock()
	prov.ready = true
	prov.mu.Unlock()

	recReady200 := httptest.NewRecorder()
	h.ServeHTTP(recReady200, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if recReady200.Code != http.StatusOK {
		t.Fatalf("expected 200 readyz, got %d", recReady200.Code)
	}

	recHealth := httptest.NewRecorder()
	h.ServeHTTP(recHealth, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if recHealth.Code != http.StatusOK || recHealth.Body.String() != "ok\n" {
		t.Fatalf("unexpected healthz: %d %q", recHealth.Code, recHealth.Body.String())
	}

	rec404 := httptest.NewRecorder()
	h.ServeHTTP(rec404, httptest.NewRequest(http.MethodGet, "/healthz/extra", nil))
	if rec404.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for unknown subpath, got %d", rec404.Code)
	}

	recRoot404 := httptest.NewRecorder()
	h.ServeHTTP(recRoot404, httptest.NewRequest(http.MethodGet, "/unknown", nil))
	if recRoot404.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for /unknown, got %d", recRoot404.Code)
	}

	rec405 := httptest.NewRecorder()
	h.ServeHTTP(rec405, httptest.NewRequest(http.MethodPost, "/api/status", nil))
	if rec405.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 on POST /api/status, got %d", rec405.Code)
	}
	if !strings.Contains(rec405.Header().Get("Allow"), "GET") || !strings.Contains(rec405.Header().Get("Allow"), "HEAD") {
		t.Fatalf("expected Allow header with GET and HEAD on 405, got %q", rec405.Header().Get("Allow"))
	}

	for _, path := range []string{"/", "/api/status", "/healthz", "/readyz"} {
		recHead := httptest.NewRecorder()
		h.ServeHTTP(recHead, httptest.NewRequest(http.MethodHead, path, nil))
		if recHead.Code != http.StatusOK {
			t.Fatalf("expected 200 on HEAD %s, got %d", path, recHead.Code)
		}
	}

	recIndex := httptest.NewRecorder()
	h.ServeHTTP(recIndex, httptest.NewRequest(http.MethodGet, "/", nil))
	if recIndex.Code != http.StatusOK {
		t.Fatalf("expected 200 on /, got %d", recIndex.Code)
	}
	if got := recIndex.Header().Get("Content-Security-Policy"); got != indexCSP {
		t.Fatalf("unexpected CSP header: %q", got)
	}
	if got := recIndex.Header().Get("X-Content-Type-Options"); got != "nosniff" {
		t.Fatalf("unexpected X-Content-Type-Options on /: %q", got)
	}
	if got := recIndex.Header().Get("Referrer-Policy"); got != "no-referrer" {
		t.Fatalf("unexpected Referrer-Policy on /: %q", got)
	}
	if got := recIndex.Header().Get("X-Frame-Options"); got != "DENY" {
		t.Fatalf("unexpected X-Frame-Options: %q", got)
	}
	if got := recIndex.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("unexpected Cache-Control: %q", got)
	}

	recAPI := httptest.NewRecorder()
	h.ServeHTTP(recAPI, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if recAPI.Code != http.StatusOK {
		t.Fatalf("expected 200 on /api/status, got %d", recAPI.Code)
	}
	if got := recAPI.Header().Get("Access-Control-Allow-Origin"); got != "" {
		t.Fatalf("must not emit Access-Control-Allow-Origin header, got %q", got)
	}
	if got := recAPI.Header().Get("X-Content-Type-Options"); got != "nosniff" {
		t.Fatalf("unexpected X-Content-Type-Options on /api/status: %q", got)
	}
	if got := recAPI.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("unexpected API Cache-Control: %q", got)
	}

	var decoded status.PublicSnapshot
	if err := json.Unmarshal(recAPI.Body.Bytes(), &decoded); err != nil {
		t.Fatalf("unmarshal /api/status: %v", err)
	}
	if len(decoded.Incidents) != 1 || decoded.Incidents[0].EndedAt != nil || decoded.Incidents[0].DurationSeconds < 85 {
		t.Fatalf("expected open incident live duration and ended_at=null: %+v", decoded.Incidents)
	}

	for _, body := range []string{recIndex.Body.String(), recAPI.Body.String()} {
		for _, forbidden := range []string{"pn-frontend", "10.42.", "restart", "kube-apiserver", "podIP", "hostIP"} {
			if strings.Contains(strings.ToLower(body), strings.ToLower(forbidden)) {
				t.Fatalf("forbidden internal term %q leaked into public output", forbidden)
			}
		}
	}
}

func TestServer_ReleasesReadLockBeforeWritingResponse(t *testing.T) {
	prov := &lockCheckingProvider{ready: true, snap: sampleSnapshot()}
	h, err := NewHandler(prov)
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	w := &lockTrackingWriter{ResponseWriter: rec, mu: &prov.mu}
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if !w.wroteBytes || w.sawLocked {
		t.Fatalf("expected handler to release RLock before writing HTTP body (wrote=%v locked=%v)", w.wroteBytes, w.sawLocked)
	}
}

func TestEndToEnd_RedactsPodMetadataRestartsAndKubeErrors(t *testing.T) {
	restarts := 7
	k8sSrv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{
			"items": [
				{
					"metadata": {
						"name": "pn-frontend-7b9d4f8c-secretpod",
						"namespace": "proj-pn",
						"uid": "uid-secret-9999",
						"labels": {"app.kubernetes.io/name": "pn-frontend"}
					},
					"status": {
						"phase": "Running",
						"podIP": "10.42.99.88",
						"hostIP": "10.0.0.77",
						"nodeName": "gke-ondemand-core-xyz",
						"conditions": [{"type": "Ready", "status": "True", "message": "dial tcp 10.42.99.88:8080: secret kubelet err"}],
						"containerStatuses": [{"name": "secret-container", "imageID": "sha256:deadbeef123456", "ready": true, "restartCount": %d}]
					}
				},
				{
					"metadata": {
						"name": "pn-backend-7b9d4f8c-secretbe",
						"uid": "uid-secret-8888",
						"labels": {"app.kubernetes.io/name": "pn-backend"}
					},
					"status": {
						"phase": "Running",
						"conditions": [{"type": "Ready", "status": "True"}],
						"containerStatuses": [{"name": "secret-api", "ready": true, "restartCount": 0}]
					}
				}
			]
		}`, restarts)
	}))
	defer k8sSrv.Close()

	caPath := filepath.Join(t.TempDir(), "ca.crt")
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: k8sSrv.Certificate().Raw})
	if err := os.WriteFile(caPath, pemBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("secret-sa-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	client, err := kube.NewClient(kube.ClientConfig{BaseURL: k8sSrv.URL, CAPath: caPath, TokenPath: tokenPath})
	if err != nil {
		t.Fatal(err)
	}

	projects := []status.ProjectConfig{
		{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}},
	}
	dataDir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	st, err := store.Open(dataDir, projects, logger, store.Options{})
	if err != nil {
		t.Fatal(err)
	}
	rt := status.NewRestartTracker()

	for step := 0; step < 2; step++ {
		if step == 1 {
			restarts = 12
		}
		pods, pollErr := client.ListPods(context.Background(), "proj-pn")
		if pollErr != nil {
			t.Fatal(pollErr)
		}
		live := status.EvaluateProjectPods(projects[0], pods)
		delta := rt.Observe(projects[0].ID, pods)
		if err := st.RecordPoll([]store.ProjectSample{{ProjectID: "proj-pn", LiveState: live, RestartDelta: delta}}, time.Now().UTC().Add(time.Duration(step)*time.Second)); err != nil {
			t.Fatal(err)
		}
	}
	if err := st.Flush(time.Now().UTC()); err != nil {
		t.Fatal(err)
	}

	dayPath := filepath.Join(dataDir, "days", time.Now().UTC().Format("2006-01-02")+".json")
	dayRaw, err := os.ReadFile(dayPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dayRaw), `"restarts":5`) {
		t.Fatalf("expected private restart delta persisted in PVC day file, got %s", string(dayRaw))
	}

	h, err := NewHandler(st)
	if err != nil {
		t.Fatal(err)
	}
	for _, ep := range []string{"/", "/api/status"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, ep, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("unexpected code on %s: %d", ep, rec.Code)
		}
		body := strings.ToLower(rec.Body.String())
		for _, forbidden := range []string{
			"secretpod", "secretbe", "uid-secret", "secret-container", "secret-api",
			"10.42.99.88", "10.0.0.77", "gke-ondemand-core-xyz", "secret kubelet err",
			"deadbeef123456", "restart", "pn-frontend", "pn-backend", "secret-sa-token",
		} {
			if strings.Contains(body, strings.ToLower(forbidden)) {
				t.Fatalf("sensitive string %q leaked in %s response", forbidden, ep)
			}
		}
	}
}
