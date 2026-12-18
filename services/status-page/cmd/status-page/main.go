package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"nacfson_pipeline/services/status-page/internal/kube"
	"nacfson_pipeline/services/status-page/internal/status"
	"nacfson_pipeline/services/status-page/internal/store"
	"nacfson_pipeline/services/status-page/internal/web"
)

type config struct {
	ListenAddr             string
	DataDir                string
	ProjectsConfig         string
	PollInterval           time.Duration
	IncidentConfirmSamples int
	IncidentResolveSamples int
	StaleAfter             time.Duration
}

func loadConfig() config {
	return config{
		ListenAddr:             envOr("LISTEN_ADDR", ":8080"),
		DataDir:                envOr("DATA_DIR", "/data"),
		ProjectsConfig:         envOr("PROJECTS_CONFIG", "/etc/status-page/projects.json"),
		PollInterval:           envDuration("POLL_INTERVAL", 30*time.Second),
		IncidentConfirmSamples: envInt("INCIDENT_CONFIRM_SAMPLES", 2),
		IncidentResolveSamples: envInt("INCIDENT_RESOLVE_SAMPLES", 2),
		StaleAfter:             envDuration("STALE_AFTER", 90*time.Second),
	}
}

func envOr(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func envDuration(key string, fallback time.Duration) time.Duration {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			return d
		}
	}
	return fallback
}

func envInt(key string, fallback int) int {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return fallback
}

func pollOnce(ctx context.Context, client kube.PodLister, projects []status.ProjectConfig, rt *status.RestartTracker, st *store.Store, logger *slog.Logger) {
	if ctx.Err() != nil {
		return
	}

	samples := make([]store.ProjectSample, 0, len(projects))
	for _, proj := range projects {
		pods, err := client.ListPods(ctx, proj.Namespace)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			logger.Error("pod list poll failed", "project_id", proj.ID, "namespace", proj.Namespace, "error", err)
			samples = append(samples, store.ProjectSample{
				ProjectID: proj.ID,
				LiveState: status.StateUnknown,
			})
			continue
		}
		liveState := status.EvaluateProjectPods(proj, pods)
		restartDelta := rt.Observe(proj.ID, pods)
		samples = append(samples, store.ProjectSample{
			ProjectID:    proj.ID,
			LiveState:    liveState,
			RestartDelta: restartDelta,
		})
	}

	if ctx.Err() != nil {
		return
	}
	if err := st.RecordPoll(samples, time.Now().UTC()); err != nil {
		logger.Error("failed to record poll snapshot", "error", err)
	}
}

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg := loadConfig()

	projects, err := status.LoadProjectsConfig(cfg.ProjectsConfig)
	if err != nil {
		logger.Error("failed to load projects configuration", "path", cfg.ProjectsConfig, "error", err)
		os.Exit(1)
	}

	kubeClient, err := kube.NewInClusterClient()
	if err != nil {
		logger.Error("failed to initialize kubernetes client", "error", err)
		os.Exit(1)
	}

	st, err := store.Open(cfg.DataDir, projects, logger, store.Options{
		ConfirmSamples: cfg.IncidentConfirmSamples,
		ResolveSamples: cfg.IncidentResolveSamples,
		StaleAfter:     cfg.StaleAfter,
	})
	if err != nil {
		logger.Error("failed to open status store", "data_dir", cfg.DataDir, "error", err)
		os.Exit(1)
	}

	webSrv, err := web.NewServer(st)
	if err != nil {
		logger.Error("failed to initialize http handler", "error", err)
		os.Exit(1)
	}
	st.SetOnUpdate(webSrv.Rebuild)

	srv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           webSrv,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    8192,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	rt := status.NewRestartTracker()
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		pollOnce(ctx, kubeClient, projects, rt, st, logger)
		ticker := time.NewTicker(cfg.PollInterval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				pollOnce(ctx, kubeClient, projects, rt, st, logger)
			}
		}
	}()

	errCh := make(chan error, 1)
	go func() {
		logger.Info("status-page server starting", "listen_addr", cfg.ListenAddr, "poll_interval", cfg.PollInterval.String())
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	exitCode := 0
	select {
	case <-ctx.Done():
		logger.Info("shutdown signal received")
	case srvErr := <-errCh:
		if srvErr != nil {
			logger.Error("http server stopped with error", "error", srvErr)
			exitCode = 1
		}
	}
	stop()

	wg.Wait()
	if err := st.Flush(time.Now().UTC()); err != nil {
		logger.Error("failed to flush store on shutdown", "error", err)
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		logger.Error("http server graceful shutdown error", "error", err)
	}
	if exitCode != 0 {
		os.Exit(exitCode)
	}
}
