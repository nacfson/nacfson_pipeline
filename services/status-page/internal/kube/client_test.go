package kube

import (
	"context"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeTempCAPEM(t *testing.T, srv *httptest.Server) string {
	t.Helper()
	cert := srv.Certificate()
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Raw})
	caPath := filepath.Join(t.TempDir(), "ca.crt")
	if err := os.WriteFile(caPath, pemBytes, 0o600); err != nil {
		t.Fatalf("write ca.crt: %v", err)
	}
	return caPath
}

func TestListPods_ReReadsTokenDecodesOnlyMinimalFields(t *testing.T) {
	var seenAuth []string
	var seenPath string
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenAuth = append(seenAuth, r.Header.Get("Authorization"))
		seenPath = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"kind": "PodList",
			"items": [
				{
					"metadata": {
						"name": "pn-frontend-7b9d4f8c-abcde",
						"namespace": "proj-pn",
						"uid": "uid-111",
						"labels": {"app.kubernetes.io/name": "pn-frontend"}
					},
					"status": {
						"phase": "Running",
						"podIP": "10.42.0.55",
						"hostIP": "10.0.0.2",
						"conditions": [{"type": "Ready", "status": "True", "message": "secret internal error"}],
						"containerStatuses": [{"name": "web", "ready": true, "restartCount": 3}]
					}
				},
				{
					"metadata": {
						"name": "pn-backend-terminating",
						"uid": "uid-222",
						"deletionTimestamp": "2026-12-17T00:00:00Z",
						"labels": {"app.kubernetes.io/name": "pn-backend"}
					},
					"status": {
						"phase": "Running",
						"conditions": [{"type": "Ready", "status": "False"}],
						"containerStatuses": [{"name": "api", "ready": false, "restartCount": 1}]
					}
				}
			]
		}`))
	}))
	defer srv.Close()

	dir := t.TempDir()
	tokenPath := filepath.Join(dir, "token")
	if err := os.WriteFile(tokenPath, []byte("token-v1\n"), 0o600); err != nil {
		t.Fatalf("write token v1: %v", err)
	}
	caPath := writeTempCAPEM(t, srv)

	client, err := NewClient(ClientConfig{
		BaseURL:   srv.URL,
		CAPath:    caPath,
		TokenPath: tokenPath,
	})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	pods, err := client.ListPods(context.Background(), "proj-pn")
	if err != nil {
		t.Fatalf("ListPods #1: %v", err)
	}
	if seenPath != "/api/v1/namespaces/proj-pn/pods" {
		t.Fatalf("unexpected path %q", seenPath)
	}
	if len(pods) != 2 {
		t.Fatalf("expected 2 pods, got %d", len(pods))
	}
	if pods[0].UID != "uid-111" || pods[0].AppName != "pn-frontend" || !pods[0].ReadyCond || pods[0].Terminating {
		t.Fatalf("unexpected pods[0]: %+v", pods[0])
	}
	if len(pods[0].Containers) != 1 || pods[0].Containers[0].RestartCount != 3 {
		t.Fatalf("unexpected pods[0].Containers: %+v", pods[0].Containers)
	}
	if pods[1].UID != "uid-222" || !pods[1].Terminating || pods[1].ReadyCond {
		t.Fatalf("unexpected pods[1]: %+v", pods[1])
	}

	if err := os.WriteFile(tokenPath, []byte("token-v2\n"), 0o600); err != nil {
		t.Fatalf("write token v2: %v", err)
	}
	if _, err := client.ListPods(context.Background(), "proj-pn"); err != nil {
		t.Fatalf("ListPods #2: %v", err)
	}
	if len(seenAuth) != 2 || seenAuth[0] != "Bearer token-v1" || seenAuth[1] != "Bearer token-v2" {
		t.Fatalf("expected rotated bearer tokens, got %+v", seenAuth)
	}
}

func TestListPods_Errors(t *testing.T) {
	dir := t.TempDir()
	tokenPath := filepath.Join(dir, "token")
	if err := os.WriteFile(tokenPath, []byte("tok"), 0o600); err != nil {
		t.Fatal(err)
	}

	t.Run("non-200 status omits response body details", func(t *testing.T) {
		srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Error(w, "forbidden details node-123", http.StatusForbidden)
		}))
		defer srv.Close()

		c, err := NewClient(ClientConfig{BaseURL: srv.URL, CAPath: writeTempCAPEM(t, srv), TokenPath: tokenPath})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.ListPods(context.Background(), "proj-pn")
		if err == nil || !strings.Contains(err.Error(), "403") || strings.Contains(err.Error(), "node-123") {
			t.Fatalf("unexpected error: %v", err)
		}
	})

	t.Run("oversized body rejected", func(t *testing.T) {
		big := strings.Repeat(" ", maxResponseBytes+10)
		srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = w.Write([]byte(big))
		}))
		defer srv.Close()

		c, err := NewClient(ClientConfig{BaseURL: srv.URL, CAPath: writeTempCAPEM(t, srv), TokenPath: tokenPath})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.ListPods(context.Background(), "proj-pn")
		if err == nil || !strings.Contains(err.Error(), "2MiB") {
			t.Fatalf("expected 2MiB limit error, got %v", err)
		}
	})

	t.Run("invalid namespace rejected", func(t *testing.T) {
		srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
		defer srv.Close()

		c, err := NewClient(ClientConfig{BaseURL: srv.URL, CAPath: writeTempCAPEM(t, srv), TokenPath: tokenPath})
		if err != nil {
			t.Fatal(err)
		}
		for _, badNS := range []string{"", ".", "..", "../kube-system", "Upper", "-leading", "trailing-", strings.Repeat("a", 64), "proj pn"} {
			if _, err := c.ListPods(context.Background(), badNS); err == nil {
				t.Fatalf("expected error for invalid namespace %q", badNS)
			}
		}
		for _, okNS := range []string{"a", "proj-pn", "proj-health", strings.Repeat("a", 63)} {
			if !IsValidNamespace(okNS) {
				t.Fatalf("expected valid namespace %q", okNS)
			}
		}
	})

	t.Run("empty token rejected", func(t *testing.T) {
		emptyTok := filepath.Join(t.TempDir(), "empty-token")
		if err := os.WriteFile(emptyTok, []byte("  \n"), 0o600); err != nil {
			t.Fatal(err)
		}
		srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
		defer srv.Close()

		c, err := NewClient(ClientConfig{BaseURL: srv.URL, CAPath: writeTempCAPEM(t, srv), TokenPath: emptyTok})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := c.ListPods(context.Background(), "proj-pn"); err == nil {
			t.Fatal("expected empty token error")
		}
	})
}
