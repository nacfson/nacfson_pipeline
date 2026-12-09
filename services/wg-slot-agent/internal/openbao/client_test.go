package openbao

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type fakeServer struct {
	logins  []map[string]string
	writes  []map[string]any
	store   map[string]string
	status  int
	tokens  []string
	loginOK bool
}

func (f *fakeServer) handler(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/v1/auth/kubernetes/login" {
		var body map[string]string
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.logins = append(f.logins, body)
		if !f.loginOK {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"auth": map[string]string{"client_token": "fixture-client-token"}})
		return
	}
	f.tokens = append(f.tokens, r.Header.Get("X-Vault-Token"))
	if f.status != 0 {
		w.WriteHeader(f.status)
		return
	}
	switch r.Method {
	case http.MethodGet:
		key, ok := f.store[r.URL.Path]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"data": map[string]string{"private_key": key}}})
	case http.MethodPost:
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.writes = append(f.writes, body)
		if _, ok := f.store[r.URL.Path]; ok {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		data, _ := body["data"].(map[string]any)
		key, _ := data["private_key"].(string)
		f.store[r.URL.Path] = key
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]int{"version": 1}})
	}
}

func setup(t *testing.T) (*fakeServer, *Client) {
	t.Helper()
	f := &fakeServer{store: map[string]string{}, loginOK: true}
	srv := httptest.NewServer(http.HandlerFunc(f.handler))
	t.Cleanup(srv.Close)
	c := New(srv.URL+"/", "wg-slot-keygen", "/kv/data/wireguard/gke/", func() (string, error) { return "fixture-sa-jwt", nil })
	return f, c
}

func TestLoginOnceAndUseClientToken(t *testing.T) {
	f, c := setup(t)
	f.store["/v1/kv/data/wireguard/gke/slot-0"] = "stored-key"
	key, found, err := c.Get(context.Background(), 0)
	if err != nil || !found || key != "stored-key" {
		t.Fatalf("Get = %q %v %v", key, found, err)
	}
	if _, _, err := c.Get(context.Background(), 1); err != nil {
		t.Fatal(err)
	}
	if len(f.logins) != 1 || f.logins[0]["role"] != "wg-slot-keygen" || f.logins[0]["jwt"] != "fixture-sa-jwt" {
		t.Fatalf("logins = %v", f.logins)
	}
	for _, tok := range f.tokens {
		if tok != "fixture-client-token" {
			t.Fatalf("X-Vault-Token = %q", tok)
		}
	}
}

func TestGetMissingSlot(t *testing.T) {
	_, c := setup(t)
	key, found, err := c.Get(context.Background(), 3)
	if err != nil || found || key != "" {
		t.Fatalf("Get = %q %v %v", key, found, err)
	}
}

func TestCreateSendsCASZero(t *testing.T) {
	f, c := setup(t)
	if err := c.Create(context.Background(), 2, "new-key\n"); err != nil {
		t.Fatal(err)
	}
	if len(f.writes) != 1 {
		t.Fatalf("writes = %d", len(f.writes))
	}
	opts, _ := f.writes[0]["options"].(map[string]any)
	data, _ := f.writes[0]["data"].(map[string]any)
	if opts["cas"] != float64(0) || data["private_key"] != "new-key" || len(data) != 1 {
		t.Fatalf("write body = %v", f.writes[0])
	}
	if f.store["/v1/kv/data/wireguard/gke/slot-2"] != "new-key" {
		t.Fatal("entry not stored at kv/data/wireguard/gke/slot-2")
	}
}

func TestCreateOnExistingEntryIsErrExists(t *testing.T) {
	f, c := setup(t)
	f.store["/v1/kv/data/wireguard/gke/slot-0"] = "old"
	if err := c.Create(context.Background(), 0, "new"); !errors.Is(err, ErrExists) {
		t.Fatalf("err = %v, want ErrExists", err)
	}
	if f.store["/v1/kv/data/wireguard/gke/slot-0"] != "old" {
		t.Fatal("existing entry overwritten")
	}
}

func TestCreateForbiddenIsErrExists(t *testing.T) {
	f, c := setup(t)
	f.status = http.StatusForbidden
	if err := c.Create(context.Background(), 0, "new"); !errors.Is(err, ErrExists) {
		t.Fatalf("err = %v, want ErrExists", err)
	}
}

func TestErrorsAreUnavailable(t *testing.T) {
	for name, mutate := range map[string]func(*fakeServer){
		"sealed":       func(f *fakeServer) { f.status = http.StatusServiceUnavailable },
		"login denied": func(f *fakeServer) { f.loginOK = false },
		"read denied":  func(f *fakeServer) { f.status = http.StatusForbidden },
	} {
		t.Run(name, func(t *testing.T) {
			f, c := setup(t)
			mutate(f)
			if _, _, err := c.Get(context.Background(), 0); !errors.Is(err, ErrUnavailable) {
				t.Fatalf("err = %v, want ErrUnavailable", err)
			}
		})
	}
	c := New("http://127.0.0.1:1", "r", "kv/data/wireguard/gke", func() (string, error) { return "jwt", nil })
	if _, _, err := c.Get(context.Background(), 0); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("unreachable err = %v, want ErrUnavailable", err)
	}
}

func TestMalformedEntry(t *testing.T) {
	f, c := setup(t)
	f.store["/v1/kv/data/wireguard/gke/slot-0"] = "  "
	if _, found, err := c.Get(context.Background(), 0); !found || !errors.Is(err, ErrMalformed) {
		t.Fatalf("found=%v err=%v, want ErrMalformed", found, err)
	}
}

func TestErrorsNeverContainKeysOrTokens(t *testing.T) {
	f, c := setup(t)
	f.status = http.StatusInternalServerError
	err := c.Create(context.Background(), 0, "secret-key-value")
	if err == nil {
		t.Fatal("expected an error")
	}
	for _, s := range []string{"secret-key-value", "fixture-client-token", "fixture-sa-jwt"} {
		if strings.Contains(err.Error(), s) {
			t.Fatalf("error leaks %q: %v", s, err)
		}
	}
}
