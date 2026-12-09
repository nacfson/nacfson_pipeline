package openbao

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

var (
	ErrUnavailable = errors.New("openbao unavailable")
	ErrExists      = errors.New("openbao entry already exists")
	ErrMalformed   = errors.New("openbao entry has no private_key")
)

type Client struct {
	Addr   string
	Role   string
	Prefix string
	HTTP   *http.Client
	JWT    func() (string, error)
	token  string
}

func New(addr, role, prefix string, jwt func() (string, error)) *Client {
	return &Client{
		Addr:   strings.TrimRight(addr, "/"),
		Role:   role,
		Prefix: strings.Trim(prefix, "/"),
		HTTP:   &http.Client{Timeout: 5 * time.Second},
		JWT:    jwt,
	}
}

func (c *Client) slotPath(slot int) string {
	return "/v1/" + c.Prefix + "/slot-" + strconv.Itoa(slot)
}

func (c *Client) send(ctx context.Context, method, path string, in any, withToken bool) (int, []byte, error) {
	var body io.Reader
	if in != nil {
		b, err := json.Marshal(in)
		if err != nil {
			return 0, nil, err
		}
		body = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.Addr+path, body)
	if err != nil {
		return 0, nil, err
	}
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if withToken {
		req.Header.Set("X-Vault-Token", c.token)
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return 0, nil, fmt.Errorf("%w: %s %s: %v", ErrUnavailable, method, path, err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return 0, nil, fmt.Errorf("%w: %s %s: %v", ErrUnavailable, method, path, err)
	}
	return resp.StatusCode, data, nil
}

func (c *Client) login(ctx context.Context) error {
	if c.token != "" {
		return nil
	}
	jwt, err := c.JWT()
	if err != nil {
		return fmt.Errorf("%w: service account token: %v", ErrUnavailable, err)
	}
	code, data, err := c.send(ctx, http.MethodPost, "/v1/auth/kubernetes/login", map[string]string{"role": c.Role, "jwt": jwt}, false)
	if err != nil {
		return err
	}
	if code != http.StatusOK {
		return fmt.Errorf("%w: login as role %s: status %d", ErrUnavailable, c.Role, code)
	}
	var out struct {
		Auth struct {
			ClientToken string `json:"client_token"`
		} `json:"auth"`
	}
	if err := json.Unmarshal(data, &out); err != nil || out.Auth.ClientToken == "" {
		return fmt.Errorf("%w: login as role %s: no client token", ErrUnavailable, c.Role)
	}
	c.token = out.Auth.ClientToken
	return nil
}

func (c *Client) Get(ctx context.Context, slot int) (string, bool, error) {
	if err := c.login(ctx); err != nil {
		return "", false, err
	}
	code, data, err := c.send(ctx, http.MethodGet, c.slotPath(slot), nil, true)
	if err != nil {
		return "", false, err
	}
	switch code {
	case http.StatusOK:
	case http.StatusNotFound:
		return "", false, nil
	default:
		return "", false, fmt.Errorf("%w: read slot %d: status %d", ErrUnavailable, slot, code)
	}
	var out struct {
		Data *struct {
			Data map[string]any `json:"data"`
		} `json:"data"`
	}
	if err := json.Unmarshal(data, &out); err != nil {
		return "", false, fmt.Errorf("%w: read slot %d: invalid response", ErrUnavailable, slot)
	}
	if out.Data == nil || out.Data.Data == nil {
		return "", false, nil
	}
	key, _ := out.Data.Data["private_key"].(string)
	key = strings.TrimSpace(key)
	if key == "" {
		return "", true, fmt.Errorf("slot %d: %w", slot, ErrMalformed)
	}
	return key, true, nil
}

func (c *Client) Create(ctx context.Context, slot int, key string) error {
	if err := c.login(ctx); err != nil {
		return err
	}
	body := map[string]any{
		"options": map[string]int{"cas": 0},
		"data":    map[string]string{"private_key": strings.TrimSpace(key)},
	}
	code, _, err := c.send(ctx, http.MethodPost, c.slotPath(slot), body, true)
	if err != nil {
		return err
	}
	switch code {
	case http.StatusOK, http.StatusNoContent:
		return nil
	case http.StatusBadRequest, http.StatusForbidden:
		return fmt.Errorf("slot %d: %w (status %d)", slot, ErrExists, code)
	default:
		return fmt.Errorf("%w: write slot %d: status %d", ErrUnavailable, slot, code)
	}
}
