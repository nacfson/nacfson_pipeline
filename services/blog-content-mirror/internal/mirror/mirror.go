package mirror

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

type Artifact struct {
	URL      string
	Revision string
	Digest   string
}

type Resolver func(ctx context.Context) (Artifact, error)

type snapshot struct {
	etag     string
	revision string
	body     []byte
	fetched  time.Time
}

type Mirror struct {
	resolve   Resolver
	client    *http.Client
	urlPrefix string
	maxBytes  int64
	current   atomic.Pointer[snapshot]
}

func New(resolve Resolver, client *http.Client, urlPrefix string, maxBytes int64) *Mirror {
	noRedirects := *client
	noRedirects.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &Mirror{resolve: resolve, client: &noRedirects, urlPrefix: urlPrefix, maxBytes: maxBytes}
}

func (m *Mirror) Ready() bool {
	return m.current.Load() != nil
}

func (m *Mirror) Sync(ctx context.Context) (string, error) {
	a, err := m.resolve(ctx)
	if err != nil {
		return "", err
	}
	etag := strconv.Quote(a.Digest)
	if cur := m.current.Load(); cur != nil && cur.etag == etag {
		return "", nil
	}
	want, ok := strings.CutPrefix(a.Digest, "sha256:")
	if !ok {
		return "", fmt.Errorf("artifact digest %q is not sha256", a.Digest)
	}
	if err := withinPrefix(a.URL, m.urlPrefix); err != nil {
		return "", err
	}
	body, err := m.download(ctx, a.URL)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(body)
	if got := hex.EncodeToString(sum[:]); got != want {
		return "", fmt.Errorf("artifact digest mismatch: status says sha256:%s, download is sha256:%s", want, got)
	}
	m.current.Store(&snapshot{etag: etag, revision: a.Revision, body: body, fetched: time.Now()})
	return a.Revision, nil
}

func withinPrefix(raw, prefix string) error {
	outside := fmt.Errorf("artifact url %q is outside %q", raw, prefix)
	p, err := url.Parse(prefix)
	if err != nil || p.Scheme == "" || p.Host == "" || p.User != nil || !strings.HasSuffix(p.Path, "/") {
		return fmt.Errorf("artifact url prefix %q must be scheme://host/path/", prefix)
	}
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != p.Scheme || u.Host != p.Host || u.User != nil || u.Opaque != "" ||
		u.RawPath != "" || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || path.Clean(u.Path) != u.Path {
		return outside
	}
	name, ok := strings.CutPrefix(u.Path, p.Path)
	if !ok || strings.Contains(name, "/") || !strings.HasSuffix(name, ".tar.gz") || name == ".tar.gz" {
		return outside
	}
	return nil
}

func (m *Mirror) download(ctx context.Context, url string) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := m.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("artifact download %s: unexpected status %d", url, resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, m.maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(body)) > m.maxBytes {
		return nil, fmt.Errorf("artifact exceeds %d bytes", m.maxBytes)
	}
	return body, nil
}

func (m *Mirror) Run(ctx context.Context, interval time.Duration, logger *slog.Logger) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		revision, err := m.Sync(ctx)
		switch {
		case err != nil && ctx.Err() == nil:
			logger.Error("artifact sync failed", "error", err.Error())
		case revision != "":
			logger.Info("artifact mirrored", "revision", revision)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (m *Mirror) ServeArtifact(w http.ResponseWriter, r *http.Request) {
	s := m.current.Load()
	if s == nil {
		http.Error(w, "artifact not mirrored yet", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("ETag", s.etag)
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("X-Artifact-Revision", s.revision)
	http.ServeContent(w, r, "", s.fetched, bytes.NewReader(s.body))
}
