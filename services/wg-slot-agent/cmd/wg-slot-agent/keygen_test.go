package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"nacfson_pipeline/services/wg-slot-agent/internal/kube"
	"nacfson_pipeline/services/wg-slot-agent/internal/kubetest"
	"nacfson_pipeline/services/wg-slot-agent/internal/openbao"
)

var now = time.Date(2026, 11, 18, 12, 0, 0, 0, time.UTC)

type fakeVault struct {
	store     map[int]string
	down      bool
	createErr map[int]error
	creates   []int
}

func newFakeVault() *fakeVault {
	return &fakeVault{store: map[int]string{}, createErr: map[int]error{}}
}

func (f *fakeVault) Get(_ context.Context, slot int) (string, bool, error) {
	if f.down {
		return "", false, fmt.Errorf("%w: test outage", openbao.ErrUnavailable)
	}
	key, ok := f.store[slot]
	return key, ok, nil
}

func (f *fakeVault) Create(_ context.Context, slot int, key string) error {
	if f.down {
		return fmt.Errorf("%w: test outage", openbao.ErrUnavailable)
	}
	if err := f.createErr[slot]; err != nil {
		return err
	}
	if _, ok := f.store[slot]; ok {
		return fmt.Errorf("slot %d: %w", slot, openbao.ErrExists)
	}
	f.store[slot] = strings.TrimSpace(key)
	f.creates = append(f.creates, slot)
	return nil
}

type recorder struct {
	reasons  []string
	messages []string
}

func (r *recorder) event(_ context.Context, _, reason, message string) {
	r.reasons = append(r.reasons, reason)
	r.messages = append(r.messages, message)
}

func (r *recorder) has(reason string) bool {
	for _, got := range r.reasons {
		if got == reason {
			return true
		}
	}
	return false
}

type failingSecretPut struct {
	keyAPI
}

func (failingSecretPut) PutSecret(context.Context, kube.Secret) error {
	return errors.New("test: secret write failed")
}

func runKeygen(t *testing.T, api *kubetest.FakeAPI, vault *fakeVault, bootstrap bool, pool ...int) (*recorder, error) {
	t.Helper()
	rec := &recorder{}
	opt := keygenOptions{Bootstrap: bootstrap, Event: rec.event}
	if vault != nil {
		opt.Vault = vault
	}
	err := keygen(context.Background(), api.Client(), pool, now, opt)
	assertNoKeyMaterial(t, api, vault, rec, err)
	return rec, err
}

func assertNoKeyMaterial(t *testing.T, api *kubetest.FakeAPI, vault *fakeVault, rec *recorder, err error) {
	t.Helper()
	var keys []string
	for _, v := range api.Secrets[keysSecret].Data {
		keys = append(keys, strings.TrimSpace(string(v)))
	}
	if vault != nil {
		for _, v := range vault.store {
			keys = append(keys, v)
		}
	}
	text := strings.Join(rec.messages, "\n")
	if err != nil {
		text += "\n" + err.Error()
	}
	for _, k := range keys {
		if k != "" && strings.Contains(text, k) {
			t.Fatal("private key material appeared in an Event or error")
		}
	}
}

func seedSecret(t *testing.T, api *kubetest.FakeAPI, keys map[int][]byte) {
	t.Helper()
	data := map[string][]byte{}
	for slot, k := range keys {
		data[keyName(slot)] = k
	}
	api.Secrets[keysSecret] = kube.Secret{Metadata: kube.ObjectMeta{Name: keysSecret, ResourceVersion: "seed"}, Type: "Opaque", Data: data}
}

func mustKey(t *testing.T) []byte {
	t.Helper()
	k, err := newPrivateKey()
	if err != nil {
		t.Fatal(err)
	}
	return k
}

func assertPublicMatches(t *testing.T, api *kubetest.FakeAPI, pool ...int) {
	t.Helper()
	s, cm := api.Secrets[keysSecret], api.ConfigMaps[publicConfig]
	for _, slot := range pool {
		pub, err := publicKey(s.Data[keyName(slot)])
		if err != nil || pub != cm.Data[pubName(slot)] {
			t.Fatalf("slot %d public key does not match its private key: %v", slot, err)
		}
	}
}

func TestKeygenBootstrapGeneratesAndStoresBeforeSecret(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	if _, err := runKeygen(t, api, vault, true, 0, 1, 2, 3); err != nil {
		t.Fatal(err)
	}
	s, cm := api.Secrets[keysSecret], api.ConfigMaps[publicConfig]
	if len(s.Data) != 4 || len(cm.Data) != 8 || len(vault.creates) != 4 {
		t.Fatalf("got %d keys, %d public entries, %d OpenBao creates; want 4, 8, 4", len(s.Data), len(cm.Data), len(vault.creates))
	}
	for slot := 0; slot < 4; slot++ {
		if !sameKey(s.Data[keyName(slot)], vault.store[slot]) {
			t.Fatalf("slot %d: Secret and OpenBao differ", slot)
		}
	}
	assertPublicMatches(t, api, 0, 1, 2, 3)
	if cm.Data["slot-3.address"] != "10.201.0.4/32" {
		t.Fatalf("slot-3.address = %q", cm.Data["slot-3.address"])
	}
}

func TestKeygenRefusesToGenerateWithoutBootstrapOrOpenBaoKeys(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	rec, err := runKeygen(t, api, vault, false, 0, 1)
	if err == nil {
		t.Fatal("keygen generated keys on an empty cluster without bootstrap")
	}
	if !strings.Contains(err.Error(), "restore the OpenBao snapshot") || !rec.has("SlotKeyMissing") {
		t.Fatalf("unexpected failure: %v (events %v)", err, rec.reasons)
	}
	if _, ok := api.Secrets[keysSecret]; ok || len(vault.creates) != 0 {
		t.Fatal("keygen wrote something after refusing")
	}
}

func TestKeygenRestoresSlotsFromOpenBao(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	for slot := 0; slot < 4; slot++ {
		vault.store[slot] = string(mustKey(t))
	}
	rec, err := runKeygen(t, api, vault, false, 0, 1, 2, 3)
	if err != nil {
		t.Fatal(err)
	}
	for slot := 0; slot < 4; slot++ {
		if !sameKey(api.Secrets[keysSecret].Data[keyName(slot)], vault.store[slot]) {
			t.Fatalf("slot %d not restored from OpenBao", slot)
		}
	}
	if len(vault.creates) != 0 {
		t.Fatalf("restore wrote to OpenBao: %v", vault.creates)
	}
	assertPublicMatches(t, api, 0, 1, 2, 3)
	if !rec.has("SlotKeysSynced") {
		t.Fatalf("events = %v", rec.reasons)
	}
}

func TestKeygenGeneratesOnlyNewSlotWhenOpenBaoHoldsOthers(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	for slot := 0; slot < 3; slot++ {
		vault.store[slot] = string(mustKey(t))
	}
	before := map[int]string{0: vault.store[0], 1: vault.store[1], 2: vault.store[2]}
	if _, err := runKeygen(t, api, vault, false, 0, 1, 2, 3); err != nil {
		t.Fatal(err)
	}
	if len(vault.creates) != 1 || vault.creates[0] != 3 {
		t.Fatalf("OpenBao creates = %v, want [3]", vault.creates)
	}
	for slot, k := range before {
		if vault.store[slot] != k || !sameKey(api.Secrets[keysSecret].Data[keyName(slot)], k) {
			t.Fatalf("slot %d changed", slot)
		}
	}
	assertPublicMatches(t, api, 0, 1, 2, 3)
}

func TestKeygenKeepsMatchingSecretUntouched(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t), 1: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	for slot, k := range keys {
		vault.store[slot] = string(k)
	}
	rec, err := runKeygen(t, api, vault, false, 0, 1)
	if err != nil {
		t.Fatal(err)
	}
	for slot, k := range keys {
		if !bytes.Equal(api.Secrets[keysSecret].Data[keyName(slot)], k) {
			t.Fatalf("slot %d key changed", slot)
		}
	}
	if len(vault.creates) != 0 || rec.has("SlotKeysSynced") || rec.has("OpenBaoUnavailable") {
		t.Fatalf("unexpected writes %v or events %v", vault.creates, rec.reasons)
	}
}

func TestKeygenBackfillsEmptyOpenBaoFromSecret(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t), 1: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	vault.store[1] = string(keys[1])
	if _, err := runKeygen(t, api, vault, false, 0, 1); err != nil {
		t.Fatal(err)
	}
	if len(vault.creates) != 1 || vault.creates[0] != 0 || !sameKey(keys[0], vault.store[0]) {
		t.Fatalf("backfill creates = %v", vault.creates)
	}
	if !bytes.Equal(api.Secrets[keysSecret].Data[keyName(0)], keys[0]) {
		t.Fatal("backfill changed the Secret")
	}
}

func TestKeygenConflictFailsAndWritesNothing(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t), 1: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	other := string(mustKey(t))
	vault.store[0] = other
	rec, err := runKeygen(t, api, vault, true, 0, 1, 2)
	if err == nil || !rec.has("SlotKeyConflict") {
		t.Fatalf("conflict not reported: %v %v", err, rec.reasons)
	}
	if vault.store[0] != other || len(vault.creates) != 0 {
		t.Fatal("OpenBao changed after a conflict")
	}
	s := api.Secrets[keysSecret]
	if !bytes.Equal(s.Data[keyName(0)], keys[0]) || len(s.Data) != 2 {
		t.Fatal("Secret changed after a conflict")
	}
	if _, ok := api.ConfigMaps[publicConfig]; ok {
		t.Fatal("public ConfigMap written after a conflict")
	}
}

func TestKeygenServesSecretWhenOpenBaoIsDown(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t), 1: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	vault.down = true
	rec, err := runKeygen(t, api, vault, false, 0, 1)
	if err != nil {
		t.Fatal(err)
	}
	if !rec.has("OpenBaoUnavailable") {
		t.Fatalf("events = %v", rec.reasons)
	}
	assertPublicMatches(t, api, 0, 1)
	vault.down = false
	if _, err := runKeygen(t, api, vault, false, 0, 1); err != nil {
		t.Fatal(err)
	}
	if len(vault.creates) != 2 {
		t.Fatalf("next run did not backfill: %v", vault.creates)
	}
}

func TestKeygenWithoutOpenBaoConfigServesSecret(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	seedSecret(t, api, map[int][]byte{0: mustKey(t)})
	rec, err := runKeygen(t, api, nil, false, 0)
	if err != nil || !rec.has("OpenBaoUnavailable") {
		t.Fatalf("err=%v events=%v", err, rec.reasons)
	}
}

func TestKeygenFailsWhenOpenBaoIsDownAndKeyIsMissing(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	vault.down = true
	rec, err := runKeygen(t, api, vault, true, 0, 1)
	if err == nil || !rec.has("OpenBaoUnavailable") {
		t.Fatalf("err=%v events=%v", err, rec.reasons)
	}
	if len(api.Secrets[keysSecret].Data) != 1 {
		t.Fatal("Secret changed while OpenBao was down")
	}
}

func TestKeygenAdoptsKeyWhenCreateRaceLoses(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	winner := string(mustKey(t))
	vault.createErr[0] = fmt.Errorf("slot 0: %w", openbao.ErrExists)
	vault.store[1] = string(mustKey(t))
	racing := &racingVault{fakeVault: vault, slot: 0, winner: winner}
	rec := &recorder{}
	err := keygen(context.Background(), api.Client(), []int{0, 1}, now, keygenOptions{Vault: racing, Event: rec.event})
	if err != nil {
		t.Fatal(err)
	}
	if !sameKey(api.Secrets[keysSecret].Data[keyName(0)], winner) {
		t.Fatal("keygen did not adopt the key that won the create race")
	}
}

type racingVault struct {
	*fakeVault
	slot   int
	winner string
	raced  bool
}

func (r *racingVault) Get(ctx context.Context, slot int) (string, bool, error) {
	if slot == r.slot && r.raced {
		return r.winner, true, nil
	}
	return r.fakeVault.Get(ctx, slot)
}

func (r *racingVault) Create(ctx context.Context, slot int, key string) error {
	if slot == r.slot {
		r.raced = true
	}
	return r.fakeVault.Create(ctx, slot, key)
}

func TestKeygenBackfillRaceWithDifferentKeyFails(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	keys := map[int][]byte{0: mustKey(t)}
	seedSecret(t, api, keys)
	vault := newFakeVault()
	racing := &racingVault{fakeVault: vault, slot: 0, winner: string(mustKey(t))}
	vault.createErr[0] = fmt.Errorf("slot 0: %w", openbao.ErrExists)
	rec := &recorder{}
	err := keygen(context.Background(), api.Client(), []int{0}, now, keygenOptions{Vault: racing, Event: rec.event})
	if err == nil || !rec.has("SlotKeyConflict") {
		t.Fatalf("err=%v events=%v", err, rec.reasons)
	}
	if !bytes.Equal(api.Secrets[keysSecret].Data[keyName(0)], keys[0]) {
		t.Fatal("Secret changed after a backfill conflict")
	}
}

func TestKeygenCrashAfterOpenBaoWriteRestoresOnRerun(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	err := keygen(context.Background(), failingSecretPut{api.Client()}, []int{0, 1}, now, keygenOptions{Vault: vault, Bootstrap: true})
	if err == nil {
		t.Fatal("expected the Secret write to fail")
	}
	if len(vault.store) != 2 {
		t.Fatalf("OpenBao holds %d keys before the Secret write, want 2", len(vault.store))
	}
	stored := map[int]string{0: vault.store[0], 1: vault.store[1]}
	if _, err := runKeygen(t, api, vault, false, 0, 1); err != nil {
		t.Fatal(err)
	}
	for slot, k := range stored {
		if !sameKey(api.Secrets[keysSecret].Data[keyName(slot)], k) {
			t.Fatalf("slot %d was regenerated instead of restored", slot)
		}
	}
	if len(vault.creates) != 2 {
		t.Fatalf("rerun created more keys: %v", vault.creates)
	}
}

func TestKeygenAddsSlotAndKeepsExistingKeys(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	if _, err := runKeygen(t, api, vault, true, 0, 1); err != nil {
		t.Fatal(err)
	}
	before := bytes.Clone(api.Secrets[keysSecret].Data[keyName(0)])
	if _, err := runKeygen(t, api, vault, false, 0, 1, 4); err != nil {
		t.Fatal(err)
	}
	s := api.Secrets[keysSecret]
	if !bytes.Equal(s.Data[keyName(0)], before) {
		t.Fatal("existing slot 0 key was overwritten")
	}
	if _, ok := s.Data[keyName(4)]; !ok || !sameKey(s.Data[keyName(4)], vault.store[4]) {
		t.Fatal("slot 4 key was not added to Secret and OpenBao")
	}
}

func TestKeygenRemovesFreeUnlistedSlot(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	if _, err := runKeygen(t, api, vault, true, 0, 1); err != nil {
		t.Fatal(err)
	}
	holder, d := "gone-node", int32(90)
	stale := now.Add(-5 * time.Minute).Format(kube.MicroTimeLayout)
	api.PutLease(kube.Lease{Metadata: kube.ObjectMeta{Name: "wg-slot-1"}, Spec: kube.LeaseSpec{HolderIdentity: &holder, LeaseDurationSeconds: &d, RenewTime: &stale}})
	if _, err := runKeygen(t, api, vault, false, 0); err != nil {
		t.Fatal(err)
	}
	if _, ok := api.Secrets[keysSecret].Data[keyName(1)]; ok {
		t.Fatal("unlisted free slot 1 key kept")
	}
	if _, ok := api.ConfigMaps[publicConfig].Data[pubName(1)]; ok {
		t.Fatal("unlisted free slot 1 public key kept")
	}
	if _, ok := vault.store[1]; !ok {
		t.Fatal("OpenBao entry for removed slot 1 was deleted")
	}
}

func TestKeygenRefusesToRemoveHeldSlot(t *testing.T) {
	api := kubetest.NewFakeAPI()
	defer api.Close()
	vault := newFakeVault()
	if _, err := runKeygen(t, api, vault, true, 0, 1); err != nil {
		t.Fatal(err)
	}
	holder, d := "node-a", int32(90)
	renewed := now.Add(-10 * time.Second).Format(kube.MicroTimeLayout)
	api.PutLease(kube.Lease{Metadata: kube.ObjectMeta{Name: "wg-slot-1"}, Spec: kube.LeaseSpec{HolderIdentity: &holder, LeaseDurationSeconds: &d, RenewTime: &renewed}})
	if _, err := runKeygen(t, api, vault, false, 0, 2); err == nil {
		t.Fatal("keygen succeeded while slot 1 is held")
	}
	s := api.Secrets[keysSecret]
	if _, ok := s.Data[keyName(1)]; !ok {
		t.Fatal("held slot 1 key removed")
	}
	if _, ok := s.Data[keyName(2)]; !ok {
		t.Fatal("slot 2 was not added while slot 1 blocked removal")
	}
}

func TestReadBootstrap(t *testing.T) {
	dir := t.TempDir()
	for content, want := range map[string]bool{"true\n": true, "false": false, "": false, "TRUE": false} {
		path := dir + "/bootstrap"
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		if got := readBootstrap(path); got != want {
			t.Fatalf("readBootstrap(%q) = %v, want %v", content, got, want)
		}
	}
	if readBootstrap(dir + "/missing") {
		t.Fatal("a missing bootstrap file must mean false")
	}
}
