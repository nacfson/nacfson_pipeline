package mirror

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
)

type upstream struct {
	srv       *httptest.Server
	body      atomic.Value
	downloads atomic.Int32
}

func newUpstream(t *testing.T, body string) *upstream {
	t.Helper()
	u := &upstream{}
	u.body.Store(body)
	u.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/redirect.tar.gz" {
			http.Redirect(w, r, "/a.tar.gz", http.StatusFound)
			return
		}
		u.downloads.Add(1)
		_, _ = w.Write([]byte(u.body.Load().(string)))
	}))
	t.Cleanup(u.srv.Close)
	return u
}

func digestOf(body string) string {
	sum := sha256.Sum256([]byte(body))
	return "sha256:" + hex.EncodeToString(sum[:])
}

func fixedResolver(a *Artifact) Resolver {
	return func(context.Context) (Artifact, error) { return *a, nil }
}

func get(t *testing.T, m *Mirror, ifNoneMatch string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/latest.tar.gz", nil)
	if ifNoneMatch != "" {
		req.Header.Set("If-None-Match", ifNoneMatch)
	}
	rec := httptest.NewRecorder()
	m.ServeArtifact(rec, req)
	return rec
}

func TestServesMirroredArtifactWithRevisionETagAnd304(t *testing.T) {
	up := newUpstream(t, "tarball-v1")
	a := &Artifact{URL: up.srv.URL + "/gitrepository/flux-system/nacfson-blog-content/aaa.tar.gz", Revision: "main@sha1:aaa", Digest: digestOf("tarball-v1")}
	m := New(fixedResolver(a), up.srv.Client(), up.srv.URL+"/gitrepository/flux-system/nacfson-blog-content/", 1<<20)

	if rec := get(t, m, ""); rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("before first sync: status %d, want 503", rec.Code)
	}
	if m.Ready() {
		t.Fatal("ready before first sync")
	}

	rev, err := m.Sync(context.Background())
	if err != nil || rev != "main@sha1:aaa" {
		t.Fatalf("sync: rev=%q err=%v", rev, err)
	}
	rec := get(t, m, "")
	if rec.Code != http.StatusOK || rec.Body.String() != "tarball-v1" {
		t.Fatalf("got %d %q, want 200 tarball-v1", rec.Code, rec.Body.String())
	}
	etag := rec.Header().Get("ETag")
	if etag != `"`+digestOf("tarball-v1")+`"` {
		t.Fatalf("etag %q", etag)
	}
	if got := rec.Header().Get("X-Artifact-Revision"); got != "main@sha1:aaa" {
		t.Fatalf("revision header %q", got)
	}

	if rec := get(t, m, etag); rec.Code != http.StatusNotModified || rec.Body.Len() != 0 {
		t.Fatalf("matching If-None-Match: got %d with %d bytes, want 304 empty", rec.Code, rec.Body.Len())
	}

	up.body.Store("tarball-v2")
	*a = Artifact{URL: up.srv.URL + "/gitrepository/flux-system/nacfson-blog-content/bbb.tar.gz", Revision: "main@sha1:bbb", Digest: digestOf("tarball-v2")}
	if rev, err := m.Sync(context.Background()); err != nil || rev != "main@sha1:bbb" {
		t.Fatalf("second sync: rev=%q err=%v", rev, err)
	}
	rec = get(t, m, etag)
	if rec.Code != http.StatusOK || rec.Body.String() != "tarball-v2" {
		t.Fatalf("stale If-None-Match after new revision: got %d %q, want 200 tarball-v2", rec.Code, rec.Body.String())
	}
}

func TestUnchangedDigestSkipsDownload(t *testing.T) {
	up := newUpstream(t, "tarball")
	a := &Artifact{URL: up.srv.URL + "/a.tar.gz", Revision: "main@sha1:aaa", Digest: digestOf("tarball")}
	m := New(fixedResolver(a), up.srv.Client(), up.srv.URL+"/", 1<<20)

	for i := 0; i < 3; i++ {
		if _, err := m.Sync(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if n := up.downloads.Load(); n != 1 {
		t.Fatalf("downloads = %d, want 1", n)
	}
}

func TestRejectedDownloadKeepsPreviousArtifact(t *testing.T) {
	up := newUpstream(t, "good")
	a := &Artifact{URL: up.srv.URL + "/a.tar.gz", Revision: "r1", Digest: digestOf("good")}
	m := New(fixedResolver(a), up.srv.Client(), up.srv.URL+"/", 8)
	if _, err := m.Sync(context.Background()); err != nil {
		t.Fatal(err)
	}

	cases := map[string]func(){
		"digest mismatch": func() {
			up.body.Store("tampered")
			*a = Artifact{URL: up.srv.URL + "/b.tar.gz", Revision: "r2", Digest: digestOf("expected")}
		},
		"url outside prefix": func() {
			*a = Artifact{URL: "http://elsewhere.example/b.tar.gz", Revision: "r2", Digest: digestOf("x")}
		},
		"non-sha256 digest": func() {
			*a = Artifact{URL: up.srv.URL + "/b.tar.gz", Revision: "r2", Digest: "sha512:abc"}
		},
		"redirect not followed": func() {
			up.body.Store("good2")
			*a = Artifact{URL: up.srv.URL + "/redirect.tar.gz", Revision: "r2", Digest: digestOf("good2")}
		},
		"oversize": func() {
			up.body.Store("123456789")
			*a = Artifact{URL: up.srv.URL + "/b.tar.gz", Revision: "r2", Digest: digestOf("123456789")}
		},
	}
	for name, setup := range cases {
		t.Run(name, func(t *testing.T) {
			setup()
			if _, err := m.Sync(context.Background()); err == nil {
				t.Fatal("sync succeeded, want error")
			}
			if rec := get(t, m, ""); rec.Code != http.StatusOK || rec.Body.String() != "good" {
				t.Fatalf("got %d %q, want previous artifact", rec.Code, rec.Body.String())
			}
		})
	}
}

func TestResolverErrorPropagates(t *testing.T) {
	m := New(func(context.Context) (Artifact, error) { return Artifact{}, errors.New("boom") }, http.DefaultClient, "", 1)
	if _, err := m.Sync(context.Background()); err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("err = %v", err)
	}
}

func TestGitRepositoryResolverReadsStatusArtifactWithCurrentToken(t *testing.T) {
	var gotAuth atomic.Value
	status := `{"status":{"artifact":{"url":"http://sc/x.tar.gz","revision":"main@sha1:abc","digest":"sha256:00"}}}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth.Store(r.Header.Get("Authorization"))
		if r.URL.Path != "/apis/source.toolkit.fluxcd.io/v1/namespaces/flux-system/gitrepositories/nacfson-blog-content" {
			http.NotFound(w, r)
			return
		}
		fmt.Fprint(w, status)
	}))
	defer srv.Close()

	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("tok-1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	resolve := GitRepositoryResolver(srv.Client(), srv.URL+"/apis/source.toolkit.fluxcd.io/v1/namespaces/flux-system/gitrepositories/nacfson-blog-content", tokenFile)

	a, err := resolve(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if a != (Artifact{URL: "http://sc/x.tar.gz", Revision: "main@sha1:abc", Digest: "sha256:00"}) {
		t.Fatalf("artifact = %+v", a)
	}
	if gotAuth.Load() != "Bearer tok-1" {
		t.Fatalf("auth = %v", gotAuth.Load())
	}

	if err := os.WriteFile(tokenFile, []byte("tok-2"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := resolve(context.Background()); err != nil {
		t.Fatal(err)
	}
	if gotAuth.Load() != "Bearer tok-2" {
		t.Fatalf("rotated token not re-read: auth = %v", gotAuth.Load())
	}

	status = `{"status":{}}`
	if _, err := resolve(context.Background()); err == nil {
		t.Fatal("want error for gitrepository without artifact")
	}
}

func TestInClusterResolverRejectsMalformedName(t *testing.T) {
	for _, in := range []string{"", "nacfson-blog-content", "/x", "ns/", "ns/a/b"} {
		if _, err := InClusterResolver(in); err == nil {
			t.Errorf("InClusterResolver(%q) succeeded", in)
		}
	}
}

func TestWithinPrefixRequiresSameAuthorityAndOneFileUnderPrefix(t *testing.T) {
	const prefix = "http://source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/nacfson-blog-content/"
	accepted := []string{
		prefix + "0123abcd.tar.gz",
	}
	rejected := []string{
		"http://source-controller.flux-system.svc.cluster.local.evil/gitrepository/flux-system/nacfson-blog-content/x.tar.gz",
		"http://source-controller.flux-system.svc.cluster.local.:8080/gitrepository/flux-system/nacfson-blog-content/x.tar.gz",
		"https://source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/nacfson-blog-content/x.tar.gz",
		"http://user@source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/nacfson-blog-content/x.tar.gz",
		prefix + "../other/x.tar.gz",
		prefix + "sub/x.tar.gz",
		prefix + "x.tar.gz?y=1",
		prefix + "x.tar.gz#frag",
		prefix + "x%2F..%2Fy.tar.gz",
		prefix + "x.zip",
		prefix + ".tar.gz",
		prefix,
		"http://source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/nacfson-blog-content-evil/x.tar.gz",
	}
	for _, u := range accepted {
		if err := withinPrefix(u, prefix); err != nil {
			t.Errorf("withinPrefix(%q) = %v, want nil", u, err)
		}
	}
	for _, u := range rejected {
		if err := withinPrefix(u, prefix); err == nil {
			t.Errorf("withinPrefix(%q) accepted, want rejection", u)
		}
	}
	for _, bad := range []string{"", "/relative/", "http://host/no-trailing-slash", "http://user@host/p/"} {
		if err := withinPrefix(prefix+"x.tar.gz", bad); err == nil {
			t.Errorf("prefix %q accepted, want rejection", bad)
		}
	}
}
