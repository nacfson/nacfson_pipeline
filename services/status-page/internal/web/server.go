package web

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"html/template"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"nacfson_pipeline/services/status-page/internal/status"
)

//go:embed templates/index.html
var templateFS embed.FS

const (
	indexCSP          = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
	defaultStaleAfter = 90 * time.Second
)

type SnapshotProvider interface {
	Snapshot(now time.Time) status.PublicSnapshot
	Ready() bool
}

type staleAfterProvider interface {
	StaleAfter() time.Duration
}

type CachedViews struct {
	HTML         []byte
	HTMLGzip     []byte
	HTMLETag     string
	HTMLGzipETag string
	LiveJSON     []byte
	LiveGzip     []byte
	LiveETag     string
	LiveGzipETag string
	FullJSON     []byte
	FullGzip     []byte
	FullETag     string
	FullGzipETag string
	HistoryETag  string
	BuiltAt      time.Time
	Stale        bool
	StaleAt      time.Time
}

type Server struct {
	provider  SnapshotProvider
	tmpl      *template.Template
	mux       *http.ServeMux
	views     atomic.Pointer[CachedViews]
	rebuildMu sync.Mutex
	gzWriter  *gzip.Writer
}

type pageProjectView struct {
	status.PublicProject
	WindowDays int
}

type pageView struct {
	Status       string
	Stale        bool
	LastSampleAt *time.Time
	HistoryETag  string
	WindowDays   int
	Projects     []pageProjectView
	Incidents    []status.PublicIncident
}

func NewHandler(provider SnapshotProvider) (http.Handler, error) {
	return NewServer(provider)
}

func NewServer(provider SnapshotProvider) (*Server, error) {
	funcs := template.FuncMap{
		"statusLabel": statusLabel,
		"bannerLabel": bannerLabel,
		"uptimeLabel": uptimeLabel,
		"formatTime": func(t *time.Time) string {
			if t == nil {
				return "pending"
			}
			return t.UTC().Format("2006-01-02 15:04:05")
		},
		"formatTimeVal": func(t time.Time) string {
			return t.UTC().Format("2006-01-02 15:04:05")
		},
		"formatDuration": formatDuration,
		"barTitle": func(d status.PublicDay) string {
			if d.UptimePct == nil {
				return d.Date + " — no data"
			}
			return fmt.Sprintf("%s — %.2f%%", d.Date, *d.UptimePct)
		},
	}

	tmpl, err := template.New("index.html").Funcs(funcs).ParseFS(templateFS, "templates/index.html")
	if err != nil {
		return nil, fmt.Errorf("parse embedded index template: %w", err)
	}

	s := &Server{
		provider: provider,
		tmpl:     tmpl,
		mux:      http.NewServeMux(),
	}
	s.mux.HandleFunc("GET /{$}", s.handleIndex)
	s.mux.HandleFunc("GET /api/status", s.handleAPIStatus)
	s.mux.HandleFunc("GET /healthz", s.handleHealthz)
	s.mux.HandleFunc("GET /readyz", s.handleReadyz)
	if err := s.rebuildErr(time.Now().UTC()); err != nil {
		return nil, err
	}
	return s, nil
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.mux.ServeHTTP(w, r)
}

func (s *Server) Rebuild(now time.Time) {
	_ = s.rebuildErr(now)
}

func (s *Server) rebuildErr(now time.Time) error {
	s.rebuildMu.Lock()
	defer s.rebuildMu.Unlock()
	return s.rebuildLocked(now)
}

func (s *Server) rebuildLocked(now time.Time) error {
	nowUTC := now.UTC()
	if cur := s.views.Load(); cur != nil && nowUTC.Before(cur.BuiltAt) {
		nowUTC = cur.BuiltAt
	}
	snap := s.provider.Snapshot(nowUTC)
	if snap.HistoryETag == "" {
		snap.HistoryETag = status.ComputeHistoryETag(snap.Projects)
	}
	liveSnap := status.BuildLiveSnapshot(snap)

	fullRaw, err := json.Marshal(snap)
	if err != nil {
		return fmt.Errorf("marshal full snapshot: %w", err)
	}
	fullRaw = append(fullRaw, '\n')

	liveRaw, err := json.Marshal(liveSnap)
	if err != nil {
		return fmt.Errorf("marshal live snapshot: %w", err)
	}
	liveRaw = append(liveRaw, '\n')

	projViews := make([]pageProjectView, len(snap.Projects))
	for i, p := range snap.Projects {
		projViews[i] = pageProjectView{
			PublicProject: p,
			WindowDays:    snap.WindowDays,
		}
	}
	view := pageView{
		Status:       snap.Status,
		Stale:        snap.Stale,
		LastSampleAt: snap.LastSampleAt,
		HistoryETag:  snap.HistoryETag,
		WindowDays:   snap.WindowDays,
		Projects:     projViews,
		Incidents:    snap.Incidents,
	}
	var htmlBuf bytes.Buffer
	if err := s.tmpl.Execute(&htmlBuf, view); err != nil {
		return fmt.Errorf("execute html template: %w", err)
	}
	htmlRaw := htmlBuf.Bytes()

	htmlGz, err := s.gzipBytesLocked(htmlRaw)
	if err != nil {
		return fmt.Errorf("gzip html: %w", err)
	}
	liveGz, err := s.gzipBytesLocked(liveRaw)
	if err != nil {
		return fmt.Errorf("gzip live json: %w", err)
	}
	fullGz, err := s.gzipBytesLocked(fullRaw)
	if err != nil {
		return fmt.Errorf("gzip full json: %w", err)
	}

	htmlHash := shortHash(htmlRaw)
	liveHash := shortHash(liveRaw)
	fullHash := shortHash(fullRaw)

	staleAfter := defaultStaleAfter
	if sp, ok := s.provider.(staleAfterProvider); ok {
		if d := sp.StaleAfter(); d > 0 {
			staleAfter = d
		}
	}
	var staleAt time.Time
	if !snap.Stale && snap.LastSampleAt != nil {
		staleAt = snap.LastSampleAt.UTC().Add(staleAfter)
	}

	s.views.Store(&CachedViews{
		HTML:         htmlRaw,
		HTMLGzip:     htmlGz,
		HTMLETag:     `"w-` + htmlHash + `"`,
		HTMLGzipETag: `"w-` + htmlHash + `-gz"`,
		LiveJSON:     liveRaw,
		LiveGzip:     liveGz,
		LiveETag:     `"l-` + liveHash + `"`,
		LiveGzipETag: `"l-` + liveHash + `-gz"`,
		FullJSON:     fullRaw,
		FullGzip:     fullGz,
		FullETag:     `"f-` + fullHash + `"`,
		FullGzipETag: `"f-` + fullHash + `-gz"`,
		HistoryETag:  snap.HistoryETag,
		BuiltAt:      nowUTC,
		Stale:        snap.Stale,
		StaleAt:      staleAt,
	})
	return nil
}

func isViewsExpired(v *CachedViews, now time.Time) bool {
	return v == nil || (!v.Stale && !v.StaleAt.IsZero() && now.After(v.StaleAt))
}

func (s *Server) getViews() *CachedViews {
	now := time.Now().UTC()
	if v := s.views.Load(); !isViewsExpired(v, now) {
		return v
	}
	s.rebuildMu.Lock()
	defer s.rebuildMu.Unlock()
	now = time.Now().UTC()
	if v := s.views.Load(); !isViewsExpired(v, now) {
		return v
	}
	_ = s.rebuildLocked(now)
	return s.views.Load()
}

func shortHash(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:8])
}

func (s *Server) gzipBytesLocked(b []byte) ([]byte, error) {
	var buf bytes.Buffer
	if s.gzWriter == nil {
		gw, err := gzip.NewWriterLevel(&buf, gzip.DefaultCompression)
		if err != nil {
			return nil, err
		}
		s.gzWriter = gw
	} else {
		s.gzWriter.Reset(&buf)
	}
	if _, err := s.gzWriter.Write(b); err != nil {
		s.gzWriter = nil
		return nil, err
	}
	if err := s.gzWriter.Close(); err != nil {
		s.gzWriter = nil
		return nil, err
	}
	return buf.Bytes(), nil
}

func acceptsGzipValues(values []string) bool {
	for _, header := range values {
		rem := header
		for rem != "" {
			var item string
			var hasComma bool
			item, rem, hasComma = strings.Cut(rem, ",")
			coding, params, hasParams := strings.Cut(item, ";")
			if strings.EqualFold(strings.TrimSpace(coding), "gzip") {
				allowed := true
				paramRem := params
				for hasParams && paramRem != "" {
					var param string
					var moreParams bool
					param, paramRem, moreParams = strings.Cut(paramRem, ";")
					k, val, ok := strings.Cut(param, "=")
					if ok && strings.EqualFold(strings.TrimSpace(k), "q") {
						if q, err := strconv.ParseFloat(strings.TrimSpace(val), 64); err == nil && q <= 0 {
							allowed = false
						}
					}
					if !moreParams {
						break
					}
				}
				if allowed {
					return true
				}
			}
			if !hasComma {
				break
			}
		}
	}
	return false
}

func normalizeETag(tag string) string {
	tag = strings.TrimSpace(tag)
	if strings.HasPrefix(tag, "W/") || strings.HasPrefix(tag, "w/") {
		tag = strings.TrimSpace(tag[2:])
	}
	return tag
}

func etagMatchesValues(values []string, etag string) bool {
	if etag == "" {
		return false
	}
	target := normalizeETag(etag)
	for _, ifNoneMatch := range values {
		rem := ifNoneMatch
		for rem != "" {
			var part string
			var hasComma bool
			part, rem, hasComma = strings.Cut(rem, ",")
			p := strings.TrimSpace(part)
			if p == "*" || (p != "" && normalizeETag(p) == target) {
				return true
			}
			if !hasComma {
				break
			}
		}
	}
	return false
}

func servePrebuilt(w http.ResponseWriter, r *http.Request, raw, gz []byte, rawETag, gzETag, contentType string, extraHeaders map[string]string) {
	useGzip := len(gz) > 0 && acceptsGzipValues(r.Header.Values("Accept-Encoding"))
	body := raw
	etag := rawETag
	if useGzip {
		body = gz
		etag = gzETag
	}

	h := w.Header()
	h.Set("Cache-Control", "public, no-cache")
	h.Set("ETag", etag)
	h.Set("Vary", "Accept-Encoding")
	h.Set("X-Content-Type-Options", "nosniff")
	for k, val := range extraHeaders {
		h.Set(k, val)
	}

	if etagMatchesValues(r.Header.Values("If-None-Match"), etag) {
		w.WriteHeader(http.StatusNotModified)
		return
	}

	h.Set("Content-Type", contentType)
	if useGzip {
		h.Set("Content-Encoding", "gzip")
	}
	h.Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead {
		_, _ = w.Write(body)
	}
}

var indexSecurityHeaders = map[string]string{
	"X-Frame-Options":         "DENY",
	"Referrer-Policy":         "no-referrer",
	"Content-Security-Policy": indexCSP,
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	v := s.getViews()
	if v == nil {
		http.Error(w, "status cache unavailable", http.StatusInternalServerError)
		return
	}
	servePrebuilt(w, r, v.HTML, v.HTMLGzip, v.HTMLETag, v.HTMLGzipETag, "text/html; charset=utf-8", indexSecurityHeaders)
}

func (s *Server) handleAPIStatus(w http.ResponseWriter, r *http.Request) {
	view := strings.TrimSpace(r.URL.Query().Get("view"))
	switch view {
	case "", "full", "live":
	default:
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		http.Error(w, "invalid view parameter", http.StatusBadRequest)
		return
	}

	v := s.getViews()
	if v == nil {
		http.Error(w, "status cache unavailable", http.StatusInternalServerError)
		return
	}
	if view == "live" {
		servePrebuilt(w, r, v.LiveJSON, v.LiveGzip, v.LiveETag, v.LiveGzipETag, "application/json; charset=utf-8", nil)
		return
	}
	servePrebuilt(w, r, v.FullJSON, v.FullGzip, v.FullETag, v.FullGzipETag, "application/json; charset=utf-8", nil)
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead {
		_, _ = w.Write([]byte("ok\n"))
	}
}

func (s *Server) handleReadyz(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	if !s.provider.Ready() {
		w.WriteHeader(http.StatusServiceUnavailable)
		if r.Method != http.MethodHead {
			_, _ = w.Write([]byte("not ready\n"))
		}
		return
	}
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead {
		_, _ = w.Write([]byte("ready\n"))
	}
}

func statusLabel(s string) string {
	switch s {
	case status.StateOperational:
		return "Operational"
	case status.StatePartialOutage:
		return "Partial Outage"
	case status.StateMajorOutage:
		return "Major Outage"
	default:
		return "Unknown"
	}
}

func bannerLabel(s string) string {
	switch s {
	case status.StateOperational:
		return "All Systems Operational"
	case status.StatePartialOutage:
		return "Partial System Outage"
	case status.StateMajorOutage:
		return "Major System Outage"
	default:
		return "Status Unavailable"
	}
}

func uptimeLabel(pct *float64) string {
	if pct == nil {
		return "No data"
	}
	return fmt.Sprintf("%.2f%% uptime", *pct)
}

func formatDuration(sec int64) string {
	if sec < 60 {
		return fmt.Sprintf("%ds", sec)
	}
	mins := sec / 60
	if mins < 60 {
		return fmt.Sprintf("%dm", mins)
	}
	hours := mins / 60
	remMins := mins % 60
	return fmt.Sprintf("%dh %dm", hours, remMins)
}
