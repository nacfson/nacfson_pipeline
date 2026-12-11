package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"nacfson_pipeline/services/blog-content-mirror/internal/mirror"
)

const maxArtifactBytes = 16 << 20

func envOrDefault(key, def string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return def
}

func fatal(logger *slog.Logger, msg string, args ...any) {
	logger.Error(msg, args...)
	os.Exit(1)
}

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))

	gitRepository := envOrDefault("GITREPOSITORY", "flux-system/nacfson-blog-content")
	urlPrefix := os.Getenv("ARTIFACT_URL_PREFIX")
	if urlPrefix == "" {
		fatal(logger, "ARTIFACT_URL_PREFIX is required")
	}
	interval, err := time.ParseDuration(envOrDefault("POLL_INTERVAL", "30s"))
	if err != nil || interval <= 0 {
		fatal(logger, "invalid POLL_INTERVAL", "value", os.Getenv("POLL_INTERVAL"))
	}

	resolver, err := mirror.InClusterResolver(gitRepository)
	if err != nil {
		fatal(logger, "cannot build in-cluster resolver", "error", err.Error(), "gitrepository", gitRepository)
	}
	m := mirror.New(resolver, &http.Client{Timeout: 30 * time.Second}, urlPrefix, maxArtifactBytes)

	mux := http.NewServeMux()
	mux.HandleFunc("GET /latest.tar.gz", m.ServeArtifact)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if !m.Ready() {
			http.Error(w, "artifact not mirrored yet", http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	})

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	go m.Run(ctx, interval, logger)

	srv := &http.Server{
		Addr:              envOrDefault("LISTEN_ADDR", ":9090"),
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
	}()

	logger.Info("blog-content-mirror listening", "addr", srv.Addr, "gitrepository", gitRepository)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		fatal(logger, "server failed", "error", err.Error())
	}
}
