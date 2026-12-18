package web

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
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

	for _, path := range []string{"/", "/api/status", "/api/status?view=live", "/healthz", "/readyz"} {
		recHead := httptest.NewRecorder()
		h.ServeHTTP(recHead, httptest.NewRequest(http.MethodHead, path, nil))
		if recHead.Code != http.StatusOK {
			t.Fatalf("expected 200 on HEAD %s, got %d", path, recHead.Code)
		}
		if recHead.Body.Len() != 0 {
			t.Fatalf("expected 0 body bytes on HEAD %s, got %d", path, recHead.Body.Len())
		}
	}

	recInvalidView := httptest.NewRecorder()
	h.ServeHTTP(recInvalidView, httptest.NewRequest(http.MethodGet, "/api/status?view=invalid", nil))
	if recInvalidView.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on invalid view, got %d", recInvalidView.Code)
	}
	if got := recInvalidView.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("expected no-store on invalid view 400, got %q", got)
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
	if got := recIndex.Header().Get("Cache-Control"); got != "public, no-cache" {
		t.Fatalf("unexpected Cache-Control on /: %q", got)
	}
	if got := recIndex.Header().Get("Vary"); got != "Accept-Encoding" {
		t.Fatalf("unexpected Vary on /: %q", got)
	}
	if got := recIndex.Header().Get("ETag"); !strings.HasPrefix(got, `"w-`) {
		t.Fatalf("expected strong ETag on /, got %q", got)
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
	if got := recAPI.Header().Get("Cache-Control"); got != "public, no-cache" {
		t.Fatalf("unexpected API Cache-Control: %q", got)
	}
	if got := recAPI.Header().Get("Vary"); got != "Accept-Encoding" {
		t.Fatalf("unexpected Vary on /api/status: %q", got)
	}
	if got := recAPI.Header().Get("ETag"); !strings.HasPrefix(got, `"f-`) {
		t.Fatalf("expected strong ETag on /api/status, got %q", got)
	}
	if got := recHealth.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("expected /healthz Cache-Control no-store, got %q", got)
	}
	if got := recReady200.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("expected /readyz Cache-Control no-store, got %q", got)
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
	for _, ep := range []string{"/", "/api/status", "/api/status?view=live"} {
		for _, useGzip := range []bool{false, true} {
			req := httptest.NewRequest(http.MethodGet, ep, nil)
			if useGzip {
				req.Header.Set("Accept-Encoding", "gzip")
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("unexpected code on %s (gzip=%v): %d", ep, useGzip, rec.Code)
			}
			rawBody := rec.Body.Bytes()
			if useGzip {
				gr, gzErr := gzip.NewReader(rec.Body)
				if gzErr != nil {
					t.Fatalf("gzip reader %s: %v", ep, gzErr)
				}
				var readErr error
				rawBody, readErr = io.ReadAll(gr)
				_ = gr.Close()
				if readErr != nil {
					t.Fatalf("gzip read %s: %v", ep, readErr)
				}
			}
			body := strings.ToLower(string(rawBody))
			for _, forbidden := range []string{
				"secretpod", "secretbe", "uid-secret", "secret-container", "secret-api",
				"10.42.99.88", "10.0.0.77", "gke-ondemand-core-xyz", "secret kubelet err",
				"deadbeef123456", "restart", "pn-frontend", "pn-backend", "secret-sa-token",
			} {
				if strings.Contains(body, strings.ToLower(forbidden)) {
					t.Fatalf("sensitive string %q leaked in %s (gzip=%v) response", forbidden, ep, useGzip)
				}
			}
		}
	}
}

func TestServer_LiveViewETag304GzipAndHostIsolation(t *testing.T) {
	prov := &fakeProvider{ready: true, snapshot: sampleSnapshot()}
	srv, err := NewServer(prov)
	if err != nil {
		t.Fatal(err)
	}

	recFull := httptest.NewRecorder()
	srv.ServeHTTP(recFull, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	recLive := httptest.NewRecorder()
	srv.ServeHTTP(recLive, httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil))

	if recFull.Code != http.StatusOK || recLive.Code != http.StatusOK {
		t.Fatalf("unexpected codes full=%d live=%d", recFull.Code, recLive.Code)
	}
	if recLive.Body.Len() >= recFull.Body.Len() {
		t.Fatalf("expected live JSON (%d B) smaller than full JSON (%d B)", recLive.Body.Len(), recFull.Body.Len())
	}

	var rawMap map[string]any
	if err := json.Unmarshal(recLive.Body.Bytes(), &rawMap); err != nil {
		t.Fatal(err)
	}
	if _, ok := rawMap["history_etag"]; !ok {
		t.Fatal("expected history_etag in live JSON")
	}
	var liveDecoded status.PublicLiveSnapshot
	if err := json.Unmarshal(recLive.Body.Bytes(), &liveDecoded); err != nil {
		t.Fatal(err)
	}
	if len(liveDecoded.Projects) != 3 || liveDecoded.Projects[0].Today.Date == "" {
		t.Fatalf("expected 3 projects with today in live JSON: %+v", liveDecoded.Projects)
	}
	if strings.Contains(recLive.Body.String(), `"days"`) {
		t.Fatal("expected days array omitted from ?view=live response")
	}

	for _, ep := range []string{"/", "/api/status", "/api/status?view=live"} {
		recBase := httptest.NewRecorder()
		srv.ServeHTTP(recBase, httptest.NewRequest(http.MethodGet, ep, nil))
		etag := recBase.Header().Get("ETag")

		for _, headerVal := range []string{etag, "W/" + etag, `"other", ` + etag, "*"} {
			req304 := httptest.NewRequest(http.MethodGet, ep, nil)
			req304.Header.Set("If-None-Match", headerVal)
			rec304 := httptest.NewRecorder()
			srv.ServeHTTP(rec304, req304)
			if rec304.Code != http.StatusNotModified || rec304.Body.Len() != 0 {
				t.Fatalf("expected 304 empty body for %s If-None-Match=%q, got %d len=%d", ep, headerVal, rec304.Code, rec304.Body.Len())
			}
		}

		reqHead304 := httptest.NewRequest(http.MethodHead, ep, nil)
		reqHead304.Header.Set("If-None-Match", etag)
		recHead304 := httptest.NewRecorder()
		srv.ServeHTTP(recHead304, reqHead304)
		if recHead304.Code != http.StatusNotModified || recHead304.Body.Len() != 0 {
			t.Fatalf("expected HEAD 304 empty body on %s, got %d", ep, recHead304.Code)
		}
	}

	reqGz := httptest.NewRequest(http.MethodGet, "/api/status", nil)
	reqGz.Header.Set("Accept-Encoding", "br, gzip;q=0.8")
	recGz := httptest.NewRecorder()
	srv.ServeHTTP(recGz, reqGz)
	gzLen := recGz.Body.Len()
	if recGz.Header().Get("Content-Encoding") != "gzip" {
		t.Fatalf("expected Content-Encoding gzip, got %q", recGz.Header().Get("Content-Encoding"))
	}
	if !strings.HasSuffix(recGz.Header().Get("ETag"), `-gz"`) {
		t.Fatalf("expected distinct gzip ETag, got %q", recGz.Header().Get("ETag"))
	}
	gr, err := gzip.NewReader(recGz.Body)
	if err != nil {
		t.Fatal(err)
	}
	uncompressed, err := io.ReadAll(gr)
	_ = gr.Close()
	if err != nil {
		t.Fatal(err)
	}
	if string(uncompressed) != recFull.Body.String() {
		t.Fatal("expected gunzipped body identical to raw full JSON")
	}
	t.Logf("payload bytes (3x90d + 1 open incident): live=%d full_raw=%d full_gz=%d", recLive.Body.Len(), recFull.Body.Len(), gzLen)

	reqGzZero := httptest.NewRequest(http.MethodGet, "/api/status", nil)
	reqGzZero.Header.Set("Accept-Encoding", "gzip;q=0")
	recGzZero := httptest.NewRecorder()
	srv.ServeHTTP(recGzZero, reqGzZero)
	if recGzZero.Header().Get("Content-Encoding") != "" || recGzZero.Header().Get("ETag") != recFull.Header().Get("ETag") {
		t.Fatalf("expected raw response when gzip;q=0, got encoding=%q etag=%q", recGzZero.Header().Get("Content-Encoding"), recGzZero.Header().Get("ETag"))
	}

	reqHostA := httptest.NewRequest(http.MethodGet, "http://evil.attacker.invalid/", nil)
	reqHostB := httptest.NewRequest(http.MethodGet, "http://status.nacfson.cloud/", nil)
	recHostA := httptest.NewRecorder()
	recHostB := httptest.NewRecorder()
	srv.ServeHTTP(recHostA, reqHostA)
	srv.ServeHTTP(recHostB, reqHostB)
	if recHostA.Body.String() != recHostB.Body.String() || recHostA.Header().Get("ETag") != recHostB.Header().Get("ETag") {
		t.Fatal("expected cached response completely isolated from request Host header")
	}
}

func TestServer_ConcurrentRebuildAndReadsAndAutoStaleExpiry(t *testing.T) {
	prov := &fakeProvider{ready: true, snapshot: sampleSnapshot()}
	srv, err := NewServer(prov)
	if err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	wg.Add(3)
	go func() {
		defer wg.Done()
		for i := 0; i < 30; i++ {
			srv.Rebuild(time.Now().UTC())
		}
	}()
	for r := 0; r < 2; r++ {
		go func() {
			defer wg.Done()
			for i := 0; i < 60; i++ {
				req := httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil)
				rec := httptest.NewRecorder()
				srv.ServeHTTP(rec, req)
				if rec.Code != http.StatusOK {
					t.Errorf("unexpected status under concurrent rebuild: %d", rec.Code)
				}
			}
		}()
	}
	wg.Wait()

	expiredSample := time.Now().UTC().Add(-2 * time.Minute)
	prov.mu.Lock()
	prov.snapshot.LastSampleAt = &expiredSample
	prov.snapshot.Stale = false
	prov.mu.Unlock()
	srv.Rebuild(expiredSample.Add(time.Second))

	vExpired := &CachedViews{
		HTML:        []byte("old"),
		LiveJSON:    []byte("{}"),
		FullJSON:    []byte("{}"),
		HTMLETag:    `"w-old"`,
		LiveETag:    `"l-old"`,
		FullETag:    `"f-old"`,
		Stale:       false,
		StaleAt:     time.Now().UTC().Add(-time.Second),
	}
	srv.views.Store(vExpired)
	prov.mu.Lock()
	prov.snapshot.Stale = true
	prov.mu.Unlock()

	recAuto := httptest.NewRecorder()
	srv.ServeHTTP(recAuto, httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil))
	var live status.PublicLiveSnapshot
	if err := json.Unmarshal(recAuto.Body.Bytes(), &live); err != nil {
		t.Fatal(err)
	}
	if !live.Stale {
		t.Fatal("expected HTTP reader to rebuild automatically once StaleAt expires")
	}
}

type countingStaleProvider struct {
	calls        atomic.Int32
	delay        time.Duration
	lastSampleAt time.Time
	staleAfter   time.Duration
}

func (c *countingStaleProvider) Snapshot(now time.Time) status.PublicSnapshot {
	c.calls.Add(1)
	if c.delay > 0 {
		time.Sleep(c.delay)
	}
	snap := sampleSnapshot()
	t := c.lastSampleAt.UTC()
	snap.LastSampleAt = &t
	snap.GeneratedAt = now.UTC()
	snap.Stale = now.UTC().Sub(t) > c.staleAfter
	return snap
}

func (c *countingStaleProvider) Ready() bool { return true }

func (c *countingStaleProvider) StaleAfter() time.Duration { return c.staleAfter }

func TestServer_DoubleCheckedExpirySingleRebuildAndMonotonicTimestamp(t *testing.T) {
	tBase := time.Now().UTC().Add(-2 * time.Minute)
	prov := &countingStaleProvider{
		delay:        15 * time.Millisecond,
		lastSampleAt: tBase,
		staleAfter:   90 * time.Second,
	}
	srv, err := NewServer(prov)
	if err != nil {
		t.Fatal(err)
	}
	prov.calls.Store(0)

	srv.views.Store(&CachedViews{
		HTML:        []byte("stale"),
		LiveJSON:    []byte("{}"),
		FullJSON:    []byte("{}"),
		HTMLETag:    `"w-old"`,
		LiveETag:    `"l-old"`,
		FullETag:    `"f-old"`,
		BuiltAt:     tBase.Add(10 * time.Second),
		Stale:       false,
		StaleAt:     time.Now().UTC().Add(-time.Second),
	})

	const callers = 20
	startCh := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(callers)
	for i := 0; i < callers; i++ {
		go func() {
			defer wg.Done()
			<-startCh
			rec := httptest.NewRecorder()
			srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil))
			if rec.Code != http.StatusOK {
				t.Errorf("unexpected status %d", rec.Code)
			}
		}()
	}
	close(startCh)
	wg.Wait()

	if got := prov.calls.Load(); got != 1 {
		t.Fatalf("expected double-checked expiry to run strictly 1 rebuild across %d concurrent requests, got %d", callers, got)
	}

	curViews := srv.views.Load()
	if curViews == nil || !curViews.Stale {
		t.Fatalf("expected rebuilt CachedViews marked stale")
	}

	srv.Rebuild(tBase.Add(15 * time.Second))
	afterOlder := srv.views.Load()
	if !afterOlder.Stale || afterOlder.BuiltAt.Before(curViews.BuiltAt) {
		t.Fatalf("expected monotonic timestamp guard to prevent older rebuild from regressing Stale=true or BuiltAt")
	}
}

func TestServer_MultiLineHeadersAndZeroAllocAdversarialParsing(t *testing.T) {
	prov := &fakeProvider{ready: true, snapshot: sampleSnapshot()}
	srv, err := NewServer(prov)
	if err != nil {
		t.Fatal(err)
	}

	reqGz := httptest.NewRequest(http.MethodGet, "/api/status", nil)
	reqGz.Header.Add("Accept-Encoding", "br")
	reqGz.Header.Add("Accept-Encoding", "deflate, gzip;q=0.9")
	recGz := httptest.NewRecorder()
	srv.ServeHTTP(recGz, reqGz)
	if recGz.Header().Get("Content-Encoding") != "gzip" {
		t.Fatalf("expected multi-line Accept-Encoding to negotiate gzip, got %q", recGz.Header().Get("Content-Encoding"))
	}
	gzETag := recGz.Header().Get("ETag")

	req304 := httptest.NewRequest(http.MethodGet, "/api/status", nil)
	req304.Header.Add("Accept-Encoding", "gzip")
	req304.Header.Add("If-None-Match", `"stale-etag"`)
	req304.Header.Add("If-None-Match", `"another", `+gzETag)
	rec304 := httptest.NewRecorder()
	srv.ServeHTTP(rec304, req304)
	if rec304.Code != http.StatusNotModified || rec304.Body.Len() != 0 {
		t.Fatalf("expected multi-line If-None-Match to return 304 empty body, got %d len=%d", rec304.Code, rec304.Body.Len())
	}

	advGzip := []string{strings.Repeat(",", 11000) + ",gzip"}
	advMissGzip := []string{strings.Repeat(",", 11000) + ",deflate"}
	advETag := []string{strings.Repeat(",", 11000) + "," + gzETag}
	advMissETag := []string{strings.Repeat(",", 11000) + `,"other"`}

	if !acceptsGzipValues(advGzip) || acceptsGzipValues(advMissGzip) {
		t.Fatal("unexpected adversarial acceptsGzipValues result")
	}
	if !etagMatchesValues(advETag, gzETag) || etagMatchesValues(advMissETag, gzETag) {
		t.Fatal("unexpected adversarial etagMatchesValues result")
	}

	if allocs := testing.AllocsPerRun(20, func() {
		_ = acceptsGzipValues(advGzip)
		_ = etagMatchesValues(advETag, gzETag)
	}); allocs != 0 {
		t.Fatalf("expected 0 heap allocations on header parsers, got %.1f", allocs)
	}
}
