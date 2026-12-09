package main

import (
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"nacfson_pipeline/services/wg-slot-agent/internal/kube"
	"nacfson_pipeline/services/wg-slot-agent/internal/openbao"
	"nacfson_pipeline/services/wg-slot-agent/internal/slots"
	"nacfson_pipeline/services/wg-slot-agent/internal/wg"
)

const (
	keysSecret   = "wg-slot-keys"
	publicConfig = "wg-slot-public"
)

type keyAPI interface {
	GetSecret(ctx context.Context, name string) (kube.Secret, error)
	PutSecret(ctx context.Context, s kube.Secret) error
	GetConfigMap(ctx context.Context, name string) (kube.ConfigMap, error)
	PutConfigMap(ctx context.Context, cm kube.ConfigMap) error
	GetLease(ctx context.Context, name string) (kube.Lease, error)
}

func keyName(slot int) string     { return "slot-" + strconv.Itoa(slot) + ".key" }
func pubName(slot int) string     { return "slot-" + strconv.Itoa(slot) + ".pub" }
func addressName(slot int) string { return "slot-" + strconv.Itoa(slot) + ".address" }

func publicKey(private []byte) (string, error) {
	raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(private)))
	if err != nil {
		return "", err
	}
	key, err := ecdh.X25519().NewPrivateKey(raw)
	if err != nil {
		return "", err
	}
	return base64.StdEncoding.EncodeToString(key.PublicKey().Bytes()), nil
}

func newPrivateKey() ([]byte, error) {
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	return []byte(base64.StdEncoding.EncodeToString(key.Bytes())), nil
}

func keyedSlots(data map[string][]byte) []int {
	var out []int
	for k := range data {
		if n, ok := strings.CutSuffix(strings.TrimPrefix(k, "slot-"), ".key"); ok && strings.HasPrefix(k, "slot-") {
			if v, err := strconv.Atoi(n); err == nil {
				out = append(out, v)
			}
		}
	}
	sort.Ints(out)
	return out
}

type vaultAPI interface {
	Get(ctx context.Context, slot int) (string, bool, error)
	Create(ctx context.Context, slot int, key string) error
}

type keygenOptions struct {
	Vault     vaultAPI
	Bootstrap bool
	Event     func(ctx context.Context, eventType, reason, message string)
}

func (o keygenOptions) emit(ctx context.Context, eventType, reason, message string) {
	if o.Event != nil {
		o.Event(ctx, eventType, reason, message)
	}
}

func sameKey(a []byte, b string) bool {
	return strings.TrimSpace(string(a)) == strings.TrimSpace(b)
}

func keygen(ctx context.Context, api keyAPI, pool []int, now time.Time, opt keygenOptions) error {
	secret, err := api.GetSecret(ctx, keysSecret)
	if errors.Is(err, kube.ErrNotFound) {
		secret = kube.Secret{Metadata: kube.ObjectMeta{Name: keysSecret}, Type: "Opaque"}
	} else if err != nil {
		return err
	}
	cm, err := api.GetConfigMap(ctx, publicConfig)
	if errors.Is(err, kube.ErrNotFound) {
		cm = kube.ConfigMap{Metadata: kube.ObjectMeta{Name: publicConfig}}
	} else if err != nil {
		return err
	}
	if secret.Data == nil {
		secret.Data = map[string][]byte{}
	}
	if cm.Data == nil {
		cm.Data = map[string]string{}
	}

	stored := map[int]string{}
	broken := map[int]bool{}
	var conflicts []string
	vaultDown, downReason := opt.Vault == nil, "OPENBAO_ADDR is not set"
	if !vaultDown {
		for _, slot := range pool {
			key, found, err := opt.Vault.Get(ctx, slot)
			if errors.Is(err, openbao.ErrUnavailable) {
				vaultDown, downReason = true, err.Error()
				break
			}
			if err != nil {
				broken[slot] = true
				conflicts = append(conflicts, err.Error())
				continue
			}
			if found {
				stored[slot] = key
			}
		}
	}
	if vaultDown {
		stored, broken, conflicts = map[int]string{}, map[int]bool{}, nil
	}

	var restore, generate, backfill, missing, refused []int
	for _, slot := range pool {
		if broken[slot] {
			continue
		}
		priv, inSecret := secret.Data[keyName(slot)]
		key, inVault := stored[slot]
		switch {
		case inSecret && vaultDown:
		case inSecret && !inVault:
			backfill = append(backfill, slot)
		case inSecret && !sameKey(priv, key):
			conflicts = append(conflicts, fmt.Sprintf("slot %d: Secret %s and OpenBao hold different keys", slot, keysSecret))
		case inSecret:
		case vaultDown:
			missing = append(missing, slot)
		case inVault:
			if _, err := publicKey([]byte(key)); err != nil {
				conflicts = append(conflicts, fmt.Sprintf("slot %d: OpenBao key is not a WireGuard private key", slot))
				continue
			}
			restore = append(restore, slot)
		case opt.Bootstrap || len(stored) > 0:
			generate = append(generate, slot)
		default:
			refused = append(refused, slot)
		}
	}
	if len(conflicts) > 0 {
		msg := strings.Join(conflicts, "; ") + "; nothing was written"
		opt.emit(ctx, "Warning", "SlotKeyConflict", msg)
		return errors.New(msg)
	}
	if len(missing) > 0 {
		msg := fmt.Sprintf("slots %v have no key in Secret %s and OpenBao is unavailable (%s); nothing was written", missing, keysSecret, downReason)
		opt.emit(ctx, "Warning", "OpenBaoUnavailable", msg)
		return errors.New(msg)
	}
	if len(refused) > 0 {
		msg := fmt.Sprintf("slots %v have no key in Secret %s or OpenBao; restore the OpenBao snapshot, or set bootstrap: \"true\" in wg-slot-pool for a brand-new cluster; nothing was written", refused, keysSecret)
		opt.emit(ctx, "Warning", "SlotKeyMissing", msg)
		return errors.New(msg)
	}

	for _, slot := range restore {
		secret.Data[keyName(slot)] = []byte(stored[slot])
	}
	for _, slot := range generate {
		priv, err := newPrivateKey()
		if err != nil {
			return err
		}
		err = opt.Vault.Create(ctx, slot, string(priv))
		if errors.Is(err, openbao.ErrExists) {
			key, found, gerr := opt.Vault.Get(ctx, slot)
			if gerr != nil || !found {
				return fmt.Errorf("slot %d: OpenBao rejected the new key and the entry cannot be read; nothing was written to Secret %s", slot, keysSecret)
			}
			priv = []byte(key)
		} else if err != nil {
			msg := fmt.Sprintf("slot %d: storing the new key in OpenBao failed (%v); nothing was written to Secret %s", slot, err, keysSecret)
			opt.emit(ctx, "Warning", "OpenBaoUnavailable", msg)
			return errors.New(msg)
		}
		secret.Data[keyName(slot)] = priv
	}
	var backedUp []int
	for _, slot := range backfill {
		priv := secret.Data[keyName(slot)]
		err := opt.Vault.Create(ctx, slot, string(priv))
		if errors.Is(err, openbao.ErrExists) {
			key, found, gerr := opt.Vault.Get(ctx, slot)
			switch {
			case gerr == nil && found && sameKey(priv, key):
				continue
			case gerr == nil && found:
				msg := fmt.Sprintf("slot %d: Secret %s and OpenBao hold different keys; nothing was written", slot, keysSecret)
				opt.emit(ctx, "Warning", "SlotKeyConflict", msg)
				return errors.New(msg)
			default:
				vaultDown, downReason = true, fmt.Sprintf("slot %d: OpenBao rejected the backup", slot)
				continue
			}
		}
		if err != nil {
			vaultDown, downReason = true, err.Error()
			continue
		}
		backedUp = append(backedUp, slot)
	}

	listed := map[int]bool{}
	for _, slot := range pool {
		listed[slot] = true
		pub, err := publicKey(secret.Data[keyName(slot)])
		if err != nil {
			return fmt.Errorf("slot %d: %w", slot, err)
		}
		cm.Data[pubName(slot)] = pub
		cm.Data[addressName(slot)] = wg.SlotAddress(slot) + "/32"
	}
	var held []string
	for _, slot := range keyedSlots(secret.Data) {
		if listed[slot] {
			continue
		}
		lease, err := api.GetLease(ctx, slots.LeaseName(slot))
		if err != nil && !errors.Is(err, kube.ErrNotFound) {
			return err
		}
		if err == nil && slots.Live(lease, now) {
			held = append(held, fmt.Sprintf("slot %d (held by %s)", slot, slots.Holder(lease)))
			continue
		}
		delete(secret.Data, keyName(slot))
		delete(cm.Data, pubName(slot))
		delete(cm.Data, addressName(slot))
	}
	if err := api.PutSecret(ctx, secret); err != nil {
		return err
	}
	if err := api.PutConfigMap(ctx, cm); err != nil {
		return err
	}
	if vaultDown {
		opt.emit(ctx, "Warning", "OpenBaoUnavailable", fmt.Sprintf("serving slots %v from Secret %s; OpenBao backup skipped this run (%s)", pool, keysSecret, downReason))
	}
	if len(restore)+len(generate)+len(backedUp) > 0 {
		opt.emit(ctx, "Normal", "SlotKeysSynced", fmt.Sprintf("restored %v, generated %v, backed up %v", restore, generate, backedUp))
	}
	if len(held) > 0 {
		return fmt.Errorf("not removed while in use, retry later: %s", strings.Join(held, ", "))
	}
	return nil
}
