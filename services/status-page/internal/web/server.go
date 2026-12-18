package web

import (
	"bytes"
	"embed"
	"encoding/json"
	"fmt"
	"html/template"
	"net/http"
	"time"

	"nacfson_pipeline/services/status-page/internal/status"
)

//go:embed templates/index.html
var templateFS embed.FS

const indexCSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

type SnapshotProvider interface {
	Snapshot(now time.Time) status.PublicSnapshot
	Ready() bool
}

type Server struct {
	provider SnapshotProvider
	tmpl     *template.Template
	mux      *http.ServeMux
}

type pageProjectView struct {
	status.PublicProject
	WindowDays int
}

type pageView struct {
	Status       string
	Stale        bool
	LastSampleAt *time.Time
	WindowDays   int
	Projects     []pageProjectView
	Incidents    []status.PublicIncident
}

func NewHandler(provider SnapshotProvider) (http.Handler, error) {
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
	return s.mux, nil
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	snap := s.provider.Snapshot(time.Now().UTC())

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
		WindowDays:   snap.WindowDays,
		Projects:     projViews,
		Incidents:    snap.Incidents,
	}

	var buf bytes.Buffer
	if err := s.tmpl.Execute(&buf, view); err != nil {
		http.Error(w, "internal rendering error", http.StatusInternalServerError)
		return
	}

	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("X-Frame-Options", "DENY")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Security-Policy", indexCSP)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(buf.Bytes())
}

func (s *Server) handleAPIStatus(w http.ResponseWriter, r *http.Request) {
	snap := s.provider.Snapshot(time.Now().UTC())
	payload, err := json.Marshal(snap)
	if err != nil {
		http.Error(w, "internal serialization error", http.StatusInternalServerError)
		return
	}
	payload = append(payload, '\n')

	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(payload)
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte("ok\n"))
}

func (s *Server) handleReadyz(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	if !s.provider.Ready() {
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte("not ready\n"))
		return
	}
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte("ready\n"))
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
