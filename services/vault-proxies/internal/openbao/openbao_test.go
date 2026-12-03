package openbao

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func newClient(t *testing.T, addr string) *Client {
	t.Helper()
	jwt := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(jwt, []byte("fake-sa-jwt\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return &Client{Addr: addr + "/", Role: "vault-notify-proxy", JWTPath: jwt}
}

func TestLoginReadWriteAndDeleteKV(t *testing.T) {
	var written map[string]any
	deleted := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/auth/kubernetes/login":
			var body map[string]string
			_ = json.NewDecoder(r.Body).Decode(&body)
			if body["role"] != "vault-notify-proxy" || body["jwt"] != "fake-sa-jwt" {
				t.Errorf("unexpected login body %+v", body)
			}
			_, _ = w.Write([]byte(`{"auth":{"client_token":"tok-1"}}`))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/kv/data/notify/discord/errors":
			if r.Header.Get("X-Vault-Token") != "tok-1" {
				t.Errorf("missing token on read")
			}
			_, _ = w.Write([]byte(`{"data":{"data":{"url":"https://discord.com/api/webhooks/1/x"}}}`))
		case r.Method == http.MethodPost && r.URL.Path == "/v1/kv/data/notify/discord/errors":
			if r.Header.Get("X-Vault-Token") != "tok-1" {
				t.Errorf("missing token on write")
			}
			b, _ := io.ReadAll(r.Body)
			_ = json.Unmarshal(b, &written)
			w.WriteHeader(http.StatusOK)
		case r.Method == http.MethodDelete && r.URL.Path == "/v1/kv/metadata/notify/discord/errors":
			if r.Header.Get("X-Vault-Token") != "tok-1" {
				t.Errorf("missing token on delete")
			}
			deleted = true
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	c := newClient(t, srv.URL)
	ctx := context.Background()
	token, err := c.Login(ctx)
	if err != nil || token != "tok-1" {
		t.Fatalf("Login = %q, %v", token, err)
	}
	data, err := c.ReadKV(ctx, token, "notify/discord/errors")
	if err != nil {
		t.Fatal(err)
	}
	if data["url"] != "https://discord.com/api/webhooks/1/x" {
		t.Fatalf("ReadKV = %+v", data)
	}
	if err := c.WriteKV(ctx, token, "notify/discord/errors", map[string]any{"url": "u"}); err != nil {
		t.Fatal(err)
	}
	inner, _ := written["data"].(map[string]any)
	if len(written) != 1 || inner["url"] != "u" {
		t.Fatalf("WriteKV body = %+v", written)
	}
	if err := c.DeleteKV(ctx, token, "notify/discord/errors"); err != nil {
		t.Fatal(err)
	}
	if !deleted {
		t.Fatal("DeleteKV did not hit metadata endpoint")
	}
}

func TestReadKVNotFoundAndDeleteErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/kv/data/missing":
			w.WriteHeader(http.StatusNotFound)
		case "/v1/kv/data/softdeleted":
			_, _ = w.Write([]byte(`{"data":{"data":null}}`))
		case "/v1/kv/metadata/already-gone":
			w.WriteHeader(http.StatusNotFound)
		case "/v1/kv/metadata/forbidden":
			w.WriteHeader(http.StatusForbidden)
		default:
			w.WriteHeader(http.StatusInternalServerError)
		}
	}))
	defer srv.Close()

	c := newClient(t, srv.URL)
	ctx := context.Background()

	if _, err := c.ReadKV(ctx, "t", "missing"); !errors.Is(err, ErrNotFound) {
		t.Errorf("404 ReadKV = %v, want ErrNotFound", err)
	}
	if _, err := c.ReadKV(ctx, "t", "softdeleted"); !errors.Is(err, ErrNotFound) {
		t.Errorf("null-data ReadKV = %v, want ErrNotFound", err)
	}
	if err := c.DeleteKV(ctx, "t", "already-gone"); err != nil {
		t.Errorf("404 DeleteKV should succeed idempotently, got %v", err)
	}
	if err := c.DeleteKV(ctx, "t", "forbidden"); err == nil {
		t.Error("403 DeleteKV should return error")
	}
}

func TestErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/auth/kubernetes/login":
			_, _ = w.Write([]byte(`{"auth":{}}`))
		default:
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	}))
	defer srv.Close()
	c := newClient(t, srv.URL)
	ctx := context.Background()

	if _, err := c.Login(ctx); err == nil {
		t.Error("expected error for missing client_token")
	}
	if _, err := c.ReadKV(ctx, "t", "a/b"); err == nil {
		t.Error("expected ReadKV status error")
	}
	if err := c.WriteKV(ctx, "t", "a/b", map[string]any{"k": "v"}); err == nil {
		t.Error("expected WriteKV status error")
	}
	if err := c.DeleteKV(ctx, "t", "a/b"); err == nil {
		t.Error("expected DeleteKV status error")
	}
	c.JWTPath = "/nonexistent/token"
	if _, err := c.Login(ctx); err == nil {
		t.Error("expected error for missing jwt file")
	}
}

func TestLoginRejectsNon200(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusForbidden)
	}))
	defer srv.Close()
	if _, err := newClient(t, srv.URL).Login(context.Background()); err == nil {
		t.Fatal("expected error")
	}
}
