package kube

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
	"net/url"
	"os"
	"strings"
	"time"
)

const (
	defaultSATokenPath = "/var/run/secrets/kubernetes.io/serviceaccount/token"
	defaultSACAPath    = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
	maxResponseBytes   = 2 << 20
	requestTimeout     = 5 * time.Second
)

type ContainerStatus struct {
	Name         string
	Ready        bool
	RestartCount int
}

type PodSummary struct {
	UID         string
	AppName     string
	Terminating bool
	Phase       string
	ReadyCond   bool
	Containers  []ContainerStatus
}

type PodLister interface {
	ListPods(ctx context.Context, namespace string) ([]PodSummary, error)
}

type Client struct {
	baseURL    string
	tokenPath  string
	httpClient *http.Client
}

type ClientConfig struct {
	BaseURL    string
	CAPath     string
	TokenPath  string
	HTTPClient *http.Client
}

func NewInClusterClient() (*Client, error) {
	host := strings.TrimSpace(os.Getenv("KUBERNETES_SERVICE_HOST"))
	port := strings.TrimSpace(os.Getenv("KUBERNETES_SERVICE_PORT"))
	if host == "" || port == "" {
		return nil, errors.New("missing KUBERNETES_SERVICE_HOST or KUBERNETES_SERVICE_PORT")
	}
	return NewClient(ClientConfig{
		BaseURL:   "https://" + net.JoinHostPort(host, port),
		CAPath:    defaultSACAPath,
		TokenPath: defaultSATokenPath,
	})
}

func NewClient(cfg ClientConfig) (*Client, error) {
	baseURL := strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/")
	if baseURL == "" {
		return nil, errors.New("baseURL is required")
	}
	tokenPath := strings.TrimSpace(cfg.TokenPath)
	if tokenPath == "" {
		tokenPath = defaultSATokenPath
	}

	httpClient := cfg.HTTPClient
	if httpClient == nil {
		tlsCfg := &tls.Config{MinVersion: tls.VersionTLS12}
		if strings.TrimSpace(cfg.CAPath) != "" {
			caPEM, err := os.ReadFile(cfg.CAPath)
			if err != nil {
				return nil, fmt.Errorf("read CA certificate: %w", err)
			}
			pool := x509.NewCertPool()
			if !pool.AppendCertsFromPEM(caPEM) {
				return nil, errors.New("invalid CA certificate PEM")
			}
			tlsCfg.RootCAs = pool
		}
		httpClient = &http.Client{
			Timeout: requestTimeout,
			Transport: &http.Transport{
				TLSClientConfig:     tlsCfg,
				MaxIdleConns:        4,
				IdleConnTimeout:     30 * time.Second,
				TLSHandshakeTimeout: 5 * time.Second,
			},
		}
	}

	return &Client{
		baseURL:    baseURL,
		tokenPath:  tokenPath,
		httpClient: httpClient,
	}, nil
}

type rawPodList struct {
	Items []rawPod `json:"items"`
}

type rawPod struct {
	Metadata struct {
		UID               string            `json:"uid"`
		Labels            map[string]string `json:"labels"`
		DeletionTimestamp string            `json:"deletionTimestamp"`
	} `json:"metadata"`
	Status struct {
		Phase      string `json:"phase"`
		Conditions []struct {
			Type   string `json:"type"`
			Status string `json:"status"`
		} `json:"conditions"`
		ContainerStatuses []struct {
			Name         string `json:"name"`
			Ready        bool   `json:"ready"`
			RestartCount int    `json:"restartCount"`
		} `json:"containerStatuses"`
	} `json:"status"`
}

func IsValidNamespace(ns string) bool {
	if len(ns) == 0 || len(ns) > 63 {
		return false
	}
	for i := 0; i < len(ns); i++ {
		b := ns[i]
		isAlphaNum := (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9')
		if isAlphaNum {
			continue
		}
		if b == '-' && i > 0 && i < len(ns)-1 {
			continue
		}
		return false
	}
	return true
}

func (c *Client) ListPods(ctx context.Context, namespace string) ([]PodSummary, error) {
	if !IsValidNamespace(namespace) {
		return nil, errors.New("invalid namespace")
	}

	tokenBytes, err := os.ReadFile(c.tokenPath)
	if err != nil {
		return nil, fmt.Errorf("read service account token: %w", err)
	}
	token := strings.TrimSpace(string(tokenBytes))
	if token == "" {
		return nil, errors.New("empty service account token")
	}

	reqCtx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()

	endpoint := c.baseURL + "/api/v1/namespaces/" + url.PathEscape(namespace) + "/pods"
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("build pod list request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("pod list request failed: %w", err)
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, maxResponseBytes+1))
	if err != nil {
		return nil, fmt.Errorf("read pod list body: %w", err)
	}
	if len(body) > maxResponseBytes {
		return nil, errors.New("pod list response exceeds 2MiB limit")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("kube api status %d", resp.StatusCode)
	}

	var decoded rawPodList
	if err := json.Unmarshal(body, &decoded); err != nil {
		return nil, fmt.Errorf("decode pod list json: %w", err)
	}

	out := make([]PodSummary, 0, len(decoded.Items))
	for _, item := range decoded.Items {
		readyCond := false
		for _, cond := range item.Status.Conditions {
			if cond.Type == "Ready" && cond.Status == "True" {
				readyCond = true
				break
			}
		}
		containers := make([]ContainerStatus, len(item.Status.ContainerStatuses))
		for i, cs := range item.Status.ContainerStatuses {
			containers[i] = ContainerStatus{
				Name:         cs.Name,
				Ready:        cs.Ready,
				RestartCount: cs.RestartCount,
			}
		}
		out = append(out, PodSummary{
			UID:         item.Metadata.UID,
			AppName:     item.Metadata.Labels["app.kubernetes.io/name"],
			Terminating: item.Metadata.DeletionTimestamp != "",
			Phase:       item.Status.Phase,
			ReadyCond:   readyCond,
			Containers:  containers,
		})
	}
	return out, nil
}
