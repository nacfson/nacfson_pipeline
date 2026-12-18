package status

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"nacfson_pipeline/services/status-page/internal/kube"
)

func TestEvaluateProjectPods(t *testing.T) {
	pnCfg := ProjectConfig{
		ID:        "proj-pn",
		Name:      "Project PN",
		Namespace: "proj-pn",
		URL:       "https://pn.nacfson.cloud",
		Workloads: []string{"pn-frontend", "pn-backend"},
	}
	blogCfg := ProjectConfig{
		ID:        "proj-blog",
		Name:      "Blog",
		Namespace: "proj-blog",
		URL:       "https://blog.nacfson.cloud",
		Workloads: []string{"blog-web"},
	}

	readyPod := func(uid, app string) kube.PodSummary {
		return kube.PodSummary{
			UID:        uid,
			AppName:    app,
			Phase:      "Running",
			ReadyCond:  true,
			Containers: []kube.ContainerStatus{{Name: "main", Ready: true}},
		}
	}

	if got := EvaluateProjectPods(pnCfg, []kube.PodSummary{readyPod("1", "pn-frontend"), readyPod("2", "pn-backend")}); got != StateOperational {
		t.Fatalf("expected operational, got %s", got)
	}

	if got := EvaluateProjectPods(pnCfg, []kube.PodSummary{readyPod("1", "pn-frontend")}); got != StatePartialOutage {
		t.Fatalf("expected partial_outage on missing pn-backend pod, got %s", got)
	}

	terminatingBackend := readyPod("2", "pn-backend")
	terminatingBackend.Terminating = true
	if got := EvaluateProjectPods(pnCfg, []kube.PodSummary{readyPod("1", "pn-frontend"), terminatingBackend}); got != StatePartialOutage {
		t.Fatalf("expected terminating pod exclusion -> partial_outage, got %s", got)
	}

	unreadyContainer := readyPod("2", "pn-backend")
	unreadyContainer.Containers[0].Ready = false
	if got := EvaluateProjectPods(pnCfg, []kube.PodSummary{readyPod("1", "pn-frontend"), unreadyContainer}); got != StatePartialOutage {
		t.Fatalf("expected unready container exclusion -> partial_outage, got %s", got)
	}

	if got := EvaluateProjectPods(pnCfg, nil); got != StateMajorOutage {
		t.Fatalf("expected major_outage with 0 pods, got %s", got)
	}

	if got := EvaluateProjectPods(blogCfg, []kube.PodSummary{readyPod("b1", "blog-web")}); got != StateOperational {
		t.Fatalf("expected blog operational, got %s", got)
	}
	if got := EvaluateProjectPods(blogCfg, []kube.PodSummary{}); got != StateMajorOutage {
		t.Fatalf("expected blog major_outage, got %s", got)
	}
}

func TestRestartTracker_BootSeedingAndUIDPruning(t *testing.T) {
	rt := NewRestartTracker()

	if delta := rt.Observe("proj-pn", []kube.PodSummary{
		{UID: "pod-1", Containers: []kube.ContainerStatus{{Name: "web", RestartCount: 5}}},
		{UID: "pod-2", Containers: []kube.ContainerStatus{{Name: "api", RestartCount: 2}}},
	}); delta != 0 {
		t.Fatalf("expected boot poll delta 0, got %d", delta)
	}
	if got := rt.TrackedUIDCount("proj-pn"); got != 2 {
		t.Fatalf("expected 2 tracked UIDs, got %d", got)
	}

	if delta := rt.Observe("proj-pn", []kube.PodSummary{
		{UID: "pod-1", Containers: []kube.ContainerStatus{{Name: "web", RestartCount: 7}}},
		{UID: "pod-3", Containers: []kube.ContainerStatus{{Name: "api", RestartCount: 1}}},
	}); delta != 2 {
		t.Fatalf("expected delta 2, got %d", delta)
	}
	if got := rt.TrackedUIDCount("proj-pn"); got != 2 {
		t.Fatalf("expected disappeared pod-2 pruned (2 UIDs total), got %d", got)
	}

	if delta := rt.Observe("proj-pn", []kube.PodSummary{
		{UID: "pod-1", Containers: []kube.ContainerStatus{{Name: "web", RestartCount: 7}}},
		{UID: "pod-3", Containers: []kube.ContainerStatus{{Name: "api", RestartCount: 3}}},
	}); delta != 2 {
		t.Fatalf("expected pod-3 restart delta 2, got %d", delta)
	}
}

func TestApplySample_BinaryBucketHysteresisAndUnknownFreeze(t *testing.T) {
	cfg := ProjectConfig{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}}
	t0 := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)

	ps := ProjectState{ConfirmedState: StateUnknown, LiveState: StateUnknown}
	ids := make(map[string]struct{})

	ApplySample(cfg, &ps, nil, StateOperational, t0, 2, 2, ids)
	if ps.ConfirmedState != StateOperational || ps.LiveState != StateOperational {
		t.Fatalf("unexpected initial state: %+v", ps)
	}

	t1 := t0.Add(30 * time.Second)
	res1 := ApplySample(cfg, &ps, nil, StatePartialOutage, t1, 2, 2, ids)
	if res1.NewIncident != nil || ps.LiveState != StatePartialOutage || ps.ConfirmedState != StateOperational {
		t.Fatalf("tick 1 should update live_state only: %+v %+v", res1, ps)
	}
	if ps.PendingBucket != BucketNonOperational || ps.PendingCount != 1 || ps.PendingSince == nil || !ps.PendingSince.Equal(t1) {
		t.Fatalf("unexpected tick 1 pending state: %+v", ps)
	}

	tUnknown := t1.Add(15 * time.Second)
	resUnknown := ApplySample(cfg, &ps, nil, StateUnknown, tUnknown, 2, 2, ids)
	if resUnknown.NewIncident != nil || ps.PendingCount != 1 || ps.LiveState != StatePartialOutage || !ps.LastSampleAt.Equal(t1) {
		t.Fatalf("unknown sample must freeze live_state, hysteresis, and last_sample_at: %+v", ps)
	}

	t2 := t1.Add(30 * time.Second)
	res2 := ApplySample(cfg, &ps, nil, StateMajorOutage, t2, 2, 2, ids)
	if res2.NewIncident == nil {
		t.Fatal("expected binary-bucket incident open across partial -> major escalation")
	}
	inc := res2.NewIncident
	ids[inc.ID] = struct{}{}
	if !inc.StartedAt.Equal(t1) {
		t.Fatalf("expected backdated started_at %v, got %v", t1, inc.StartedAt)
	}
	if inc.Severity != StateMajorOutage || inc.PeakSeverity != StateMajorOutage || len(inc.Transitions) != 2 {
		t.Fatalf("unexpected opened incident: %+v", inc)
	}

	t3 := t2.Add(30 * time.Second)
	res3 := ApplySample(cfg, &ps, inc, StateOperational, t3, 2, 2, ids)
	if res3.IncidentResolved || ps.PendingBucket != BucketOperational || ps.PendingCount != 1 {
		t.Fatalf("tick 1 operational should keep incident open: %+v %+v", res3, ps)
	}

	t4 := t3.Add(30 * time.Second)
	res4 := ApplySample(cfg, &ps, inc, StateOperational, t4, 2, 2, ids)
	if !res4.IncidentResolved || inc.Status != IncidentResolved || inc.EndedAt == nil || !inc.EndedAt.Equal(t3) {
		t.Fatalf("tick 2 operational should resolve backdated to t3: %+v %+v", res4, inc)
	}
	if inc.DurationSeconds != 60 {
		t.Fatalf("expected duration 60s (t3 - t1), got %d", inc.DurationSeconds)
	}
	if ps.ActiveIncidentID != "" || ps.ConfirmedState != StateOperational || ps.PendingCount != 0 {
		t.Fatalf("expected cleared active incident and pending fields: %+v", ps)
	}
}

func TestComputeBannerStatus_IgnoresUnknownAndEvaluatesKnown(t *testing.T) {
	projects := []ProjectConfig{
		{ID: "proj-pn"},
		{ID: "proj-health"},
		{ID: "proj-blog"},
	}

	cases := []struct {
		name   string
		states map[string]string
		want   string
	}{
		{
			name:   "all unknown",
			states: map[string]string{"proj-pn": StateUnknown, "proj-health": StateUnknown, "proj-blog": StateUnknown},
			want:   StateUnknown,
		},
		{
			name:   "two operational one unknown returns operational",
			states: map[string]string{"proj-pn": StateOperational, "proj-health": StateOperational, "proj-blog": StateUnknown},
			want:   StateOperational,
		},
		{
			name:   "one major one operational returns partial",
			states: map[string]string{"proj-pn": StateMajorOutage, "proj-health": StateOperational, "proj-blog": StateUnknown},
			want:   StatePartialOutage,
		},
		{
			name:   "all known major returns major",
			states: map[string]string{"proj-pn": StateMajorOutage, "proj-health": StateMajorOutage, "proj-blog": StateUnknown},
			want:   StateMajorOutage,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			stMap := make(map[string]ProjectState, len(tc.states))
			for id, s := range tc.states {
				stMap[id] = ProjectState{LiveState: s}
			}
			if got := ComputeBannerStatus(projects, stMap); got != tc.want {
				t.Fatalf("got %q, want %q", got, tc.want)
			}
		})
	}
}

func TestDayStatusForProject_SuppressesSingleTickDeployBlip(t *testing.T) {
	day := time.Date(2026, 12, 17, 0, 0, 0, 0, time.UTC)
	now := day.Add(12 * time.Hour)

	counters := DayCounters{OperationalSamples: 99, MajorOutageSamples: 1}
	statusStr, pct := DayStatusForProject(day, counters, "proj-blog", nil, now)
	if statusStr != DayStatusOperational || pct == nil || *pct != 99.0 {
		t.Fatalf("expected operational green bar with 99.0%% uptime on suppressed 1-tick blip, got %s %v", statusStr, pct)
	}

	noDataStatus, noDataPct := DayStatusForProject(day, DayCounters{UnknownSamples: 5}, "proj-blog", nil, now)
	if noDataStatus != DayStatusNoData || noDataPct != nil {
		t.Fatalf("expected no_data with nil pct, got %s %v", noDataStatus, noDataPct)
	}

	ended := day.Add(25 * time.Hour)
	inc := Incident{
		ID:           "inc-1",
		ProjectID:    "proj-pn",
		Status:       IncidentResolved,
		Severity:     StatePartialOutage,
		PeakSeverity: StateMajorOutage,
		StartedAt:    day.Add(23*time.Hour + 50*time.Minute),
		EndedAt:      &ended,
		Transitions: []Transition{
			{At: day.Add(23*time.Hour + 50*time.Minute), State: StatePartialOutage},
			{At: day.Add(24*time.Hour + 5*time.Minute), State: StateMajorOutage},
			{At: ended, State: StateOperational},
		},
	}

	day1Status, _ := DayStatusForProject(day, DayCounters{OperationalSamples: 100, PartialOutageSamples: 2}, "proj-pn", []Incident{inc}, now)
	if day1Status != DayStatusPartialOutage {
		t.Fatalf("expected Day 1 partial_outage bar, got %s", day1Status)
	}
	day2Status, _ := DayStatusForProject(day.Add(24*time.Hour), DayCounters{OperationalSamples: 100, MajorOutageSamples: 2}, "proj-pn", []Incident{inc}, ended.Add(time.Hour))
	if day2Status != DayStatusMajorOutage {
		t.Fatalf("expected Day 2 major_outage bar, got %s", day2Status)
	}
}

func TestLoadProjectsConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "projects.json")
	if err := os.WriteFile(path, []byte(`[{"id":"proj-pn","name":"Project PN","namespace":"proj-pn","url":"https://pn.nacfson.cloud","workloads":[" pn-frontend ","pn-backend"]}]`), 0o600); err != nil {
		t.Fatal(err)
	}
	cfgs, err := LoadProjectsConfig(path)
	if err != nil || len(cfgs) != 1 || cfgs[0].ID != "proj-pn" || cfgs[0].Workloads[0] != "pn-frontend" {
		t.Fatalf("unexpected result: %+v err=%v", cfgs, err)
	}

	invalidConfigs := []string{
		`[{"id":"proj-pn","name":"Project PN","namespace":"proj-pn","url":"javascript:alert(1)","workloads":["pn-frontend"]}]`,
		`[{"id":"proj-pn","name":"Project PN","namespace":"proj-pn","url":"https://","workloads":["pn-frontend"]}]`,
		`[{"id":"proj-pn","name":"Project PN","namespace":"..","url":"https://pn.nacfson.cloud","workloads":["pn-frontend"]}]`,
		`[{"id":"proj-pn","name":"Project PN","namespace":"proj-pn","url":"https://pn.nacfson.cloud","workloads":["   "]}]`,
		`[{"id":"proj-pn","name":"Project PN","namespace":"proj-pn","url":"https://pn.nacfson.cloud","workloads":["pn-frontend","pn-frontend"]}]`,
	}
	for i, raw := range invalidConfigs {
		badPath := filepath.Join(t.TempDir(), "bad.json")
		if err := os.WriteFile(badPath, []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadProjectsConfig(badPath); err == nil {
			t.Fatalf("case %d unexpectedly succeeded: %s", i, raw)
		}
	}
}

func TestApplySample_OpenEscalationInterruptedRecoveryAndConfirm3(t *testing.T) {
	cfg := ProjectConfig{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}}
	t0 := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)

	ps := ProjectState{ConfirmedState: StateOperational, LiveState: StateOperational}
	ids := make(map[string]struct{})

	ApplySample(cfg, &ps, nil, StatePartialOutage, t0, 3, 2, ids)
	ApplySample(cfg, &ps, nil, StateMajorOutage, t0.Add(30*time.Second), 3, 2, ids)
	resOpen := ApplySample(cfg, &ps, nil, StatePartialOutage, t0.Add(60*time.Second), 3, 2, ids)
	if resOpen.NewIncident == nil {
		t.Fatal("expected incident to open on 3rd non-operational tick")
	}
	inc := resOpen.NewIncident
	if inc.PeakSeverity != StateMajorOutage || inc.Severity != StatePartialOutage || len(inc.Transitions) != 3 {
		t.Fatalf("expected intermediate major_outage transition preserved: %+v", inc)
	}
	bar, _ := DayStatusForProject(time.Date(2026, 12, 17, 0, 0, 0, 0, time.UTC), DayCounters{OperationalSamples: 10, PartialOutageSamples: 2, MajorOutageSamples: 1}, "proj-pn", []Incident{*inc}, t0.Add(2*time.Minute))
	if bar != DayStatusMajorOutage {
		t.Fatalf("expected red major_outage day bar from confirm3 intermediate spike, got %s", bar)
	}

	ApplySample(cfg, &ps, inc, StateMajorOutage, t0.Add(90*time.Second), 3, 2, ids)
	ApplySample(cfg, &ps, inc, StatePartialOutage, t0.Add(120*time.Second), 3, 2, ids)
	ApplySample(cfg, &ps, inc, StateOperational, t0.Add(150*time.Second), 3, 2, ids)
	if ps.PendingCount != 1 || ps.PendingBucket != BucketOperational {
		t.Fatalf("expected recovery pending count 1: %+v", ps)
	}
	ApplySample(cfg, &ps, inc, StatePartialOutage, t0.Add(180*time.Second), 3, 2, ids)
	if ps.PendingCount != 0 || ps.PendingBucket != "" || inc.Status != IncidentOpen {
		t.Fatalf("expected interrupted recovery streak reset: ps=%+v inc=%+v", ps, inc)
	}

	ApplySample(cfg, &ps, inc, StateOperational, t0.Add(210*time.Second), 3, 2, ids)
	resRes := ApplySample(cfg, &ps, inc, StateOperational, t0.Add(240*time.Second), 3, 2, ids)
	if !resRes.IncidentResolved || inc.Status != IncidentResolved || inc.PeakSeverity != StateMajorOutage {
		t.Fatalf("expected resolved incident preserving PeakSeverity=major_outage: %+v", inc)
	}
}

func TestDayStatusForProject_EmptyAndOperationalOnlyTransitionsFallback(t *testing.T) {
	day := time.Date(2026, 12, 17, 0, 0, 0, 0, time.UTC)
	end := day.Add(2 * time.Hour)
	inc := Incident{
		ID:           "inc-empty-trans",
		ProjectID:    "proj-pn",
		Status:       IncidentOpen,
		Severity:     StatePartialOutage,
		PeakSeverity: StatePartialOutage,
		StartedAt:    day.Add(time.Hour),
		Transitions:  nil,
	}
	cfg := ProjectConfig{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}}
	ps := ProjectState{ConfirmedState: StatePartialOutage, LiveState: StateOperational, ActiveIncidentID: inc.ID, PendingBucket: BucketOperational, PendingCount: 1, PendingSince: &end}
	ApplySample(cfg, &ps, &inc, StateOperational, end.Add(30*time.Second), 2, 2, nil)

	bar, _ := DayStatusForProject(day, DayCounters{OperationalSamples: 10, PartialOutageSamples: 2}, "proj-pn", []Incident{inc}, end.Add(time.Minute))
	if bar != DayStatusPartialOutage {
		t.Fatalf("expected resolved empty-transition incident to paint partial_outage, got %s", bar)
	}

	opOnlyInc := Incident{
		ID:           "inc-op-only",
		ProjectID:    "proj-pn",
		Status:       IncidentResolved,
		Severity:     StateMajorOutage,
		PeakSeverity: StateMajorOutage,
		StartedAt:    day.Add(time.Hour),
		EndedAt:      &end,
		Transitions:  []Transition{{At: end, State: StateOperational}},
	}
	bar2, _ := DayStatusForProject(day, DayCounters{OperationalSamples: 10, MajorOutageSamples: 2}, "proj-pn", []Incident{opOnlyInc}, end.Add(time.Minute))
	if bar2 != DayStatusMajorOutage {
		t.Fatalf("expected operational-only transitions fallback to paint major_outage, got %s", bar2)
	}
}

func TestComputeHistoryETag_StableAcrossTodayUptimeTicksAndSensitiveToCalendarChanges(t *testing.T) {
	pct100 := 100.0
	pct998 := 99.80
	pct995 := 99.50
	makeProjects := func(todayPct *float64) []PublicProject {
		days := make([]PublicDay, 90)
		for i := 0; i < 89; i++ {
			days[i] = PublicDay{
				Date:      time.Date(2026, 9, 20, 0, 0, 0, 0, time.UTC).AddDate(0, 0, i).Format("2006-01-02"),
				Status:    DayStatusOperational,
				UptimePct: &pct100,
			}
		}
		days[89] = PublicDay{
			Date:      "2026-12-18",
			Status:    DayStatusOperational,
			UptimePct: todayPct,
		}
		return []PublicProject{
			{ID: "proj-pn", Name: "Project PN", URL: "https://pn.nacfson.cloud", Status: StateOperational, Uptime90Pct: &pct100, Days: days},
		}
	}

	base := makeProjects(&pct998)
	baseTag := ComputeHistoryETag(base)

	todayTick := makeProjects(&pct995)
	if got := ComputeHistoryETag(todayTick); got != baseTag {
		t.Fatalf("expected same HistoryETag when only today uptime_pct changes: %s vs %s", got, baseTag)
	}

	backdatedYesterday := makeProjects(&pct998)
	backdatedYesterday[0].Days[88].Status = DayStatusPartialOutage
	if got := ComputeHistoryETag(backdatedYesterday); got == baseTag {
		t.Fatalf("expected HistoryETag to change when days[88].Status changes (midnight-backdated incident)")
	}

	todayBarFlip := makeProjects(&pct998)
	todayBarFlip[0].Days[89].Status = DayStatusPartialOutage
	if got := ComputeHistoryETag(todayBarFlip); got == baseTag {
		t.Fatalf("expected HistoryETag to change when days[89].Status flips")
	}

	midnightRoll := makeProjects(&pct998)
	midnightRoll[0].Days[89].Date = "2026-12-19"
	if got := ComputeHistoryETag(midnightRoll); got == baseTag {
		t.Fatalf("expected HistoryETag to change when days[89].Date rolls at UTC midnight")
	}

	metaFlip := makeProjects(&pct998)
	metaFlip[0].Name = "Project PN Renamed"
	if got := ComputeHistoryETag(metaFlip); got == baseTag {
		t.Fatalf("expected HistoryETag to change when project metadata changes")
	}
}

func TestBuildLiveSnapshot(t *testing.T) {
	pct100 := 100.0
	pct995 := 99.50
	now := time.Date(2026, 12, 18, 4, 31, 0, 0, time.UTC)
	full := PublicSnapshot{
		Status:       StatePartialOutage,
		Stale:        false,
		GeneratedAt:  now,
		LastSampleAt: &now,
		WindowDays:   90,
		Projects: []PublicProject{
			{
				ID:          "proj-pn",
				Name:        "Project PN",
				URL:         "https://pn.nacfson.cloud",
				Status:      StatePartialOutage,
				Uptime90Pct: &pct100,
				Days: []PublicDay{
					{Date: "2026-12-17", Status: DayStatusOperational, UptimePct: &pct100},
					{Date: "2026-12-18", Status: DayStatusPartialOutage, UptimePct: &pct995},
				},
			},
		},
		Incidents: []PublicIncident{
			{ID: "inc-1", ProjectID: "proj-pn", ProjectName: "Project PN", Status: IncidentOpen, Severity: StatePartialOutage, StartedAt: now},
		},
	}
	full.HistoryETag = ComputeHistoryETag(full.Projects)

	live := BuildLiveSnapshot(full)
	if live.HistoryETag != full.HistoryETag || live.Status != full.Status || live.WindowDays != 90 {
		t.Fatalf("unexpected live snapshot header fields: %+v", live)
	}
	if len(live.Projects) != 1 || live.Projects[0].Today.Date != "2026-12-18" || live.Projects[0].Today.Status != DayStatusPartialOutage {
		t.Fatalf("expected live today equal to rightmost day: %+v", live.Projects)
	}
	if len(live.Incidents) != 1 || live.Incidents[0].ID != "inc-1" {
		t.Fatalf("expected incidents preserved in live snapshot: %+v", live.Incidents)
	}
}
