package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"nacfson_pipeline/services/status-page/internal/kube"
	"nacfson_pipeline/services/status-page/internal/status"
	"nacfson_pipeline/services/status-page/internal/store"
	"nacfson_pipeline/services/status-page/internal/web"
)

type fakeLister struct {
	pods        map[string][]kube.PodSummary
	errs        map[string]error
	onList      func(namespace string)
	callCount   int
	sawDeadline bool
}

func (f *fakeLister) ListPods(ctx context.Context, namespace string) ([]kube.PodSummary, error) {
	f.callCount++
	if _, ok := ctx.Deadline(); ok {
		f.sawDeadline = true
	}
	if f.onList != nil {
		f.onList(namespace)
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err, ok := f.errs[namespace]; ok {
		return nil, err
	}
	return f.pods[namespace], nil
}

func TestPollOnce_PartialFailurePreservesKnownState(t *testing.T) {
	projects := []status.ProjectConfig{
		{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}},
		{ID: "proj-health", Name: "Health", Namespace: "proj-health", URL: "https://health.nacfson.cloud", Workloads: []string{"health-frontend", "health-backend"}},
		{ID: "proj-blog", Name: "Blog", Namespace: "proj-blog", URL: "https://blog.nacfson.cloud", Workloads: []string{"blog-web"}},
	}
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	st, err := store.Open(t.TempDir(), projects, logger, store.Options{})
	if err != nil {
		t.Fatal(err)
	}
	rt := status.NewRestartTracker()
	ready := func(uid, app string) kube.PodSummary {
		return kube.PodSummary{
			UID:        uid,
			AppName:    app,
			Phase:      "Running",
			ReadyCond:  true,
			Containers: []kube.ContainerStatus{{Name: "main", Ready: true}},
		}
	}
	lister := &fakeLister{
		pods: map[string][]kube.PodSummary{
			"proj-pn":     {ready("1", "pn-frontend"), ready("2", "pn-backend")},
			"proj-health": {ready("3", "health-frontend"), ready("4", "health-backend")},
		},
		errs: map[string]error{
			"proj-blog": errors.New("timeout"),
		},
	}

	pollOnce(context.Background(), lister, projects, rt, st, logger)
	snap := st.Snapshot(time.Now().UTC())
	if snap.Status != status.StateOperational {
		t.Fatalf("expected operational banner ignoring unknown proj-blog, got %s", snap.Status)
	}
	if !snap.Stale || snap.LastSampleAt != nil {
		t.Fatalf("expected top-level stale=true and last_sample_at=nil when proj-blog failed: stale=%v last=%v", snap.Stale, snap.LastSampleAt)
	}
}

func TestPollOnce_AbortsOnContextCancelWithoutRecordingUnknown(t *testing.T) {
	projects := []status.ProjectConfig{
		{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}},
		{ID: "proj-health", Name: "Health", Namespace: "proj-health", URL: "https://health.nacfson.cloud", Workloads: []string{"health-frontend", "health-backend"}},
		{ID: "proj-blog", Name: "Blog", Namespace: "proj-blog", URL: "https://blog.nacfson.cloud", Workloads: []string{"blog-web"}},
	}
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	st, err := store.Open(t.TempDir(), projects, logger, store.Options{})
	if err != nil {
		t.Fatal(err)
	}
	rt := status.NewRestartTracker()
	ready := func(uid, app string) kube.PodSummary {
		return kube.PodSummary{UID: uid, AppName: app, Phase: "Running", ReadyCond: true, Containers: []kube.ContainerStatus{{Name: "main", Ready: true}}}
	}
	lister := &fakeLister{
		pods: map[string][]kube.PodSummary{
			"proj-pn":     {ready("1", "pn-frontend"), ready("2", "pn-backend")},
			"proj-health": {ready("3", "health-frontend"), ready("4", "health-backend")},
			"proj-blog":   {ready("5", "blog-web")},
		},
	}

	pollOnce(context.Background(), lister, projects, rt, st, logger)
	snapBefore := st.Snapshot(time.Now().UTC())
	if snapBefore.Status != status.StateOperational || lister.callCount != 3 {
		t.Fatalf("expected operational after 3 calls, got status=%s calls=%d", snapBefore.Status, lister.callCount)
	}

	preCanceled, preCancelFn := context.WithCancel(context.Background())
	preCancelFn()
	pollOnce(preCanceled, lister, projects, rt, st, logger)
	if lister.callCount != 3 {
		t.Fatalf("expected pre-canceled context to skip polling, calls=%d", lister.callCount)
	}

	midCtx, midCancel := context.WithCancel(context.Background())
	lister.onList = func(ns string) {
		if ns == "proj-health" {
			midCancel()
		}
	}
	pollOnce(midCtx, lister, projects, rt, st, logger)
	snapAfter := st.Snapshot(time.Now().UTC())
	if snapAfter.Status != status.StateOperational || snapAfter.Stale {
		t.Fatalf("expected aborted poll not to overwrite cached operational state: status=%s stale=%v", snapAfter.Status, snapAfter.Stale)
	}
	if lister.sawDeadline {
		t.Fatal("expected pollOnce not to impose a shared parent deadline")
	}
}

func TestMainWiring_PollOnceTriggersCachedViewsRebuild(t *testing.T) {
	projects := []status.ProjectConfig{
		{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}},
		{ID: "proj-health", Name: "Health", Namespace: "proj-health", URL: "https://health.nacfson.cloud", Workloads: []string{"health-frontend", "health-backend"}},
		{ID: "proj-blog", Name: "Blog", Namespace: "proj-blog", URL: "https://blog.nacfson.cloud", Workloads: []string{"blog-web"}},
	}
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	st, err := store.Open(t.TempDir(), projects, logger, store.Options{})
	if err != nil {
		t.Fatal(err)
	}
	webSrv, err := web.NewServer(st)
	if err != nil {
		t.Fatal(err)
	}
	st.SetOnUpdate(webSrv.Rebuild)

	recBefore := httptest.NewRecorder()
	webSrv.ServeHTTP(recBefore, httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil))
	var before status.PublicLiveSnapshot
	if err := json.Unmarshal(recBefore.Body.Bytes(), &before); err != nil {
		t.Fatal(err)
	}
	if before.Status != status.StateUnknown {
		t.Fatalf("expected initial cached status unknown, got %s", before.Status)
	}

	rt := status.NewRestartTracker()
	ready := func(uid, app string) kube.PodSummary {
		return kube.PodSummary{UID: uid, AppName: app, Phase: "Running", ReadyCond: true, Containers: []kube.ContainerStatus{{Name: "main", Ready: true}}}
	}
	lister := &fakeLister{
		pods: map[string][]kube.PodSummary{
			"proj-pn":     {ready("1", "pn-frontend"), ready("2", "pn-backend")},
			"proj-health": {ready("3", "health-frontend"), ready("4", "health-backend")},
			"proj-blog":   {ready("5", "blog-web")},
		},
	}

	pollOnce(context.Background(), lister, projects, rt, st, logger)

	recAfter := httptest.NewRecorder()
	webSrv.ServeHTTP(recAfter, httptest.NewRequest(http.MethodGet, "/api/status?view=live", nil))
	var after status.PublicLiveSnapshot
	if err := json.Unmarshal(recAfter.Body.Bytes(), &after); err != nil {
		t.Fatal(err)
	}
	if after.Status != status.StateOperational || after.Stale {
		t.Fatalf("expected cached live view immediately rebuilt to operational after pollOnce: %+v", after)
	}
	if recAfter.Header().Get("ETag") == "" || recAfter.Header().Get("ETag") == recBefore.Header().Get("ETag") {
		t.Fatalf("expected live ETag updated across pollOnce: before=%q after=%q", recBefore.Header().Get("ETag"), recAfter.Header().Get("ETag"))
	}
}
