package mirror

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

const (
	tokenPath = "/var/run/secrets/kubernetes.io/serviceaccount/token"
	caPath    = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
)

func InClusterResolver(gitRepository string) (Resolver, error) {
	namespace, name, ok := strings.Cut(gitRepository, "/")
	if !ok || namespace == "" || name == "" || strings.Contains(name, "/") {
		return nil, fmt.Errorf("gitrepository %q must be <namespace>/<name>", gitRepository)
	}
	host, port := os.Getenv("KUBERNETES_SERVICE_HOST"), os.Getenv("KUBERNETES_SERVICE_PORT")
	if host == "" || port == "" {
		return nil, errors.New("KUBERNETES_SERVICE_HOST/PORT not set")
	}
	caPEM, err := os.ReadFile(caPath)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("no certificates in %s", caPath)
	}
	client := &http.Client{
		Timeout:   10 * time.Second,
		Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}},
	}
	url := "https://" + net.JoinHostPort(host, port) +
		"/apis/source.toolkit.fluxcd.io/v1/namespaces/" + namespace + "/gitrepositories/" + name
	return GitRepositoryResolver(client, url, tokenPath), nil
}

func GitRepositoryResolver(client *http.Client, url, tokenFile string) Resolver {
	return func(ctx context.Context) (Artifact, error) {
		token, err := os.ReadFile(tokenFile)
		if err != nil {
			return Artifact{}, err
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			return Artifact{}, err
		}
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(token)))
		req.Header.Set("Accept", "application/json")
		resp, err := client.Do(req)
		if err != nil {
			return Artifact{}, err
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return Artifact{}, fmt.Errorf("get %s: unexpected status %d", url, resp.StatusCode)
		}
		var obj struct {
			Status struct {
				Artifact *struct {
					URL      string `json:"url"`
					Revision string `json:"revision"`
					Digest   string `json:"digest"`
				} `json:"artifact"`
			} `json:"status"`
		}
		if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&obj); err != nil {
			return Artifact{}, fmt.Errorf("decode gitrepository: %w", err)
		}
		a := obj.Status.Artifact
		if a == nil || a.URL == "" || a.Digest == "" {
			return Artifact{}, errors.New("gitrepository has no artifact yet")
		}
		return Artifact{URL: a.URL, Revision: a.Revision, Digest: a.Digest}, nil
	}
}
