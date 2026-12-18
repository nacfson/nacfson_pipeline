package store

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"nacfson_pipeline/services/status-page/internal/status"
)

func testProjects() []status.ProjectConfig {
	return []status.ProjectConfig{
		{ID: "proj-pn", Name: "Project PN", Namespace: "proj-pn", URL: "https://pn.nacfson.cloud", Workloads: []string{"pn-frontend", "pn-backend"}},
		{ID: "proj-health", Name: "Health", Namespace: "proj-health", URL: "https://health.nacfson.cloud", Workloads: []string{"health-frontend", "health-backend"}},
		{ID: "proj-blog", Name: "Blog", Namespace: "proj-blog", URL: "https://blog.nacfson.cloud", Workloads: []string{"blog-web"}},
	}
}

func TestStore_CrashReconciliationAndRestartHysteresis(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	t0 := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)

	st, err := Open(dir, projects, logger, Options{ConfirmSamples: 2, ResolveSamples: 2, StaleAfter: 90 * time.Second})
	if err != nil {
		t.Fatalf("Open #1: %v", err)
	}
	if !st.Ready() {
		t.Fatal("expected store Ready")
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StatePartialOutage},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0); err != nil {
		t.Fatal(err)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateMajorOutage},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0.Add(30*time.Second)); err != nil {
		t.Fatal(err)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0.Add(60*time.Second)); err != nil {
		t.Fatal(err)
	}

	st2, err := Open(dir, projects, logger, Options{ConfirmSamples: 2, ResolveSamples: 2, StaleAfter: 90 * time.Second})
	if err != nil {
		t.Fatalf("Open #2 across restart: %v", err)
	}
	snapMid := st2.Snapshot(t0.Add(70 * time.Second))
	if len(snapMid.Incidents) != 1 || snapMid.Incidents[0].Status != status.IncidentOpen {
		t.Fatalf("expected open incident preserved across restart after 1 operational tick: %+v", snapMid.Incidents)
	}

	if err := st2.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0.Add(90*time.Second)); err != nil {
		t.Fatal(err)
	}

	snapDone := st2.Snapshot(t0.Add(100 * time.Second))
	if snapDone.Incidents[0].Status != status.IncidentResolved || snapDone.Incidents[0].DurationSeconds != 60 {
		t.Fatalf("expected resolved incident backdated to t+60s across restart: %+v", snapDone.Incidents[0])
	}
}

func TestStore_AdoptsOrphanOpenIncidentAfterCrash(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	t0 := time.Date(2026, 12, 17, 11, 0, 0, 0, time.UTC)

	if err := os.MkdirAll(filepath.Join(dir, "days"), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "state.json.tmp"), []byte("{half"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "incidents.json"), incidentsFile{
		SchemaVersion: 1,
		Incidents: []status.Incident{
			{
				ID:           "inc-older",
				ProjectID:    "proj-pn",
				ProjectName:  "Project PN",
				Status:       status.IncidentOpen,
				Severity:     status.StatePartialOutage,
				PeakSeverity: status.StatePartialOutage,
				StartedAt:    t0,
			},
			{
				ID:           "inc-newer",
				ProjectID:    "proj-pn",
				ProjectName:  "Project PN",
				Status:       status.IncidentOpen,
				Severity:     status.StateMajorOutage,
				PeakSeverity: status.StateMajorOutage,
				StartedAt:    t0.Add(2 * time.Minute),
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "state.json"), stateFile{
		SchemaVersion: 1,
		UpdatedAt:     t0,
		Projects: map[string]status.ProjectState{
			"proj-pn": {ConfirmedState: status.StateOperational, LiveState: status.StateOperational, ActiveIncidentID: ""},
		},
	}); err != nil {
		t.Fatal(err)
	}

	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatalf("Open reconcile: %v", err)
	}
	if _, err := os.Stat(filepath.Join(dir, "state.json.tmp")); !os.IsNotExist(err) {
		t.Fatal("expected leftover .tmp file removed")
	}
	snap := st.Snapshot(t0.Add(3 * time.Minute))
	openCount := 0
	for _, inc := range snap.Incidents {
		if inc.Status == status.IncidentOpen {
			openCount++
			if inc.ID != "inc-newer" {
				t.Fatalf("expected newest open incident adopted, got %s", inc.ID)
			}
		}
	}
	if openCount != 1 {
		t.Fatalf("expected exactly 1 open incident, got %d", openCount)
	}
	if st.state.Projects["proj-pn"].ActiveIncidentID != "inc-newer" {
		t.Fatalf("expected state bound to inc-newer, got %s", st.state.Projects["proj-pn"].ActiveIncidentID)
	}
}

func TestStore_QuarantinesCorruptFilesAcrossAllTypes(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	if err := os.MkdirAll(filepath.Join(dir, "days"), 0o750); err != nil {
		t.Fatal(err)
	}
	today := time.Now().UTC().Format("2006-01-02")
	_ = os.WriteFile(filepath.Join(dir, "state.json"), []byte("{corrupt"), 0o600)
	_ = os.WriteFile(filepath.Join(dir, "incidents.json"), []byte("{corrupt"), 0o600)
	_ = os.WriteFile(filepath.Join(dir, "days", today+".json"), []byte("{corrupt"), 0o600)

	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatalf("expected Open to recover from corrupt files, got %v", err)
	}
	if !st.Ready() {
		t.Fatal("expected store ready")
	}

	checkQuarantine := func(folder, prefix string) {
		entries, _ := os.ReadDir(folder)
		for _, e := range entries {
			if strings.HasPrefix(e.Name(), prefix+".corrupt.") {
				return
			}
		}
		t.Fatalf("expected quarantined %s in %s", prefix, folder)
	}
	checkQuarantine(dir, "state.json")
	checkQuarantine(dir, "incidents.json")
	checkQuarantine(filepath.Join(dir, "days"), today+".json")
}

func TestStore_DirtyDaysMidnightRolloverAnd90DayPruning(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()

	now := time.Now().UTC()
	todayMidnight := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	dayOld := todayMidnight.AddDate(0, 0, -100)
	dayClosing := todayMidnight.Add(23*time.Hour + 59*time.Minute + 45*time.Second)
	dayNext := todayMidnight.Add(24*time.Hour + 15*time.Second)

	if err := os.MkdirAll(filepath.Join(dir, "days"), 0o750); err != nil {
		t.Fatal(err)
	}
	oldPath := filepath.Join(dir, "days", dayOld.Format("2006-01-02")+".json")
	_ = atomicWriteJSON(oldPath, dayFile{SchemaVersion: 1, Date: dayOld.Format("2006-01-02"), Projects: map[string]status.DayCounters{}})

	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatal(err)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational, RestartDelta: 1},
		{ProjectID: "proj-health", LiveState: status.StateUnknown},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, dayClosing); err != nil {
		t.Fatal(err)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational},
		{ProjectID: "proj-health", LiveState: status.StateUnknown},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, dayNext); err != nil {
		t.Fatal(err)
	}

	if _, err := os.Stat(oldPath); !os.IsNotExist(err) {
		t.Fatal("expected >90d day file pruned")
	}

	closingPath := filepath.Join(dir, "days", dayClosing.Format("2006-01-02")+".json")
	rawClosing, err := os.ReadFile(closingPath)
	if err != nil {
		t.Fatalf("expected closing day flushed cleanly at midnight rollover: %v", err)
	}
	var df dayFile
	if err := json.Unmarshal(rawClosing, &df); err != nil {
		t.Fatal(err)
	}
	if df.Projects["proj-pn"].OperationalSamples != 1 || df.Projects["proj-pn"].Restarts != 1 {
		t.Fatalf("unexpected closing day counters: %+v", df.Projects["proj-pn"])
	}

	snap := st.Snapshot(dayNext.Add(10 * time.Second))
	if snap.Status != status.StateOperational || !snap.Stale {
		t.Fatalf("expected banner operational + stale=true when proj-health never succeeded: status=%s stale=%v", snap.Status, snap.Stale)
	}
	if snap.LastSampleAt != nil {
		t.Fatalf("expected top-level last_sample_at=nil when one project has never succeeded, got %v", snap.LastSampleAt)
	}
	if len(snap.Projects[0].Days) != 90 {
		t.Fatalf("expected 90 days in snapshot, got %d", len(snap.Projects[0].Days))
	}
}

func TestStore_TransientAPIBlipRetainsCachedStatusAndNeverEmitsUnstaleUnknown(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	now := time.Now().UTC()
	t0 := now.Add(-2 * time.Minute)

	st, err := Open(dir, projects, logger, Options{StaleAfter: 90 * time.Second})
	if err != nil {
		t.Fatal(err)
	}

	snapBoot := st.Snapshot(now)
	if snapBoot.Status != status.StateUnknown || !snapBoot.Stale {
		t.Fatalf("expected status=unknown with stale=true before first poll: status=%s stale=%v", snapBoot.Status, snapBoot.Stale)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational},
		{ProjectID: "proj-health", LiveState: status.StatePartialOutage},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0); err != nil {
		t.Fatal(err)
	}

	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateUnknown},
		{ProjectID: "proj-health", LiveState: status.StateUnknown},
		{ProjectID: "proj-blog", LiveState: status.StateUnknown},
	}, t0.Add(30*time.Second)); err != nil {
		t.Fatal(err)
	}

	snapCached := st.Snapshot(t0.Add(45 * time.Second))
	if snapCached.Status != status.StatePartialOutage || snapCached.Stale {
		t.Fatalf("expected cached partial_outage and stale=false within 90s: status=%s stale=%v", snapCached.Status, snapCached.Stale)
	}
	snapStale := st.Snapshot(t0.Add(95 * time.Second))
	if snapStale.Status != status.StatePartialOutage || !snapStale.Stale {
		t.Fatalf("expected cached partial_outage + stale=true after 90s: status=%s stale=%v", snapStale.Status, snapStale.Stale)
	}
}

func TestStore_ReconciliationClearsPendingAndStuckConfirmedState(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	now := time.Now().UTC()
	todayMidnight := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	tPending := todayMidnight.Add(time.Hour)
	tInc := todayMidnight.Add(2 * time.Hour)

	if err := os.MkdirAll(filepath.Join(dir, "days"), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "days", todayMidnight.Format("2006-01-02")+".json"), dayFile{
		SchemaVersion: 1,
		Date:          todayMidnight.Format("2006-01-02"),
		Projects: map[string]status.DayCounters{
			"proj-pn": {OperationalSamples: 10, PartialOutageSamples: 2},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "incidents.json"), incidentsFile{
		SchemaVersion: 1,
		Incidents: []status.Incident{
			{ID: "inc-old-empty", ProjectID: "proj-pn", ProjectName: "Project PN", Status: status.IncidentOpen, Severity: status.StatePartialOutage, PeakSeverity: status.StatePartialOutage, StartedAt: tPending},
			{ID: "inc-adopted", ProjectID: "proj-pn", ProjectName: "Project PN", Status: status.IncidentOpen, Severity: status.StateMajorOutage, PeakSeverity: status.StateMajorOutage, StartedAt: tInc},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "state.json"), stateFile{
		SchemaVersion: 1,
		UpdatedAt:     tInc,
		Projects: map[string]status.ProjectState{
			"proj-pn":     {ConfirmedState: status.StateOperational, LiveState: status.StatePartialOutage, StateSince: &tPending, PendingBucket: status.BucketNonOperational, PendingCount: 1, PendingSince: &tPending, PendingPeakSeverity: status.StatePartialOutage, ActiveIncidentID: ""},
			"proj-health": {ConfirmedState: status.StateMajorOutage, LiveState: status.StateOperational, StateSince: &tPending, PendingBucket: status.BucketOperational, PendingCount: 1, PendingSince: &tPending, ActiveIncidentID: "inc-orphan", LastSampleAt: &tInc},
			"proj-blog":   {ConfirmedState: status.StateMajorOutage, LiveState: status.StateOperational, StateSince: &tPending, ActiveIncidentID: "", LastSampleAt: &tInc},
		},
	}); err != nil {
		t.Fatal(err)
	}

	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatal(err)
	}

	pn := st.state.Projects["proj-pn"]
	if pn.ActiveIncidentID != "inc-adopted" || pn.ConfirmedState != status.StateMajorOutage || pn.PendingCount != 0 || pn.PendingBucket != "" || pn.StateSince == nil || !pn.StateSince.Equal(tInc) {
		t.Fatalf("expected adopted incident to clear pending fields and sync StateSince: %+v", pn)
	}
	health := st.state.Projects["proj-health"]
	if health.ActiveIncidentID != "" || health.ConfirmedState != status.StateOperational || health.PendingCount != 0 || health.StateSince == nil || !health.StateSince.Equal(tInc) {
		t.Fatalf("expected orphan active_incident_id and recovery streak cleared: %+v", health)
	}
	blog := st.state.Projects["proj-blog"]
	if blog.ConfirmedState != status.StateOperational || blog.StateSince == nil || !blog.StateSince.Equal(tInc) {
		t.Fatalf("expected stuck non-operational ConfirmedState reset cleanly: %+v", blog)
	}

	snap := st.Snapshot(todayMidnight.Add(3 * time.Hour))
	if snap.Projects[0].Days[len(snap.Projects[0].Days)-1].Status != status.DayStatusMajorOutage {
		t.Fatalf("expected adopted+superseded outage to mark day major_outage, got %+v", snap.Projects[0].Days[len(snap.Projects[0].Days)-1])
	}
}

func TestStore_IncidentRetentionPrunesResolvedKeepsOpenAndCaps1000(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	now := time.Now().UTC()
	todayMidnight := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	day5Start := todayMidnight.AddDate(0, 0, -5).Add(12 * time.Hour)
	day5End := day5Start.Add(5 * time.Minute)
	oldEnd := now.AddDate(0, 0, -95)
	oldOpenStart := now.AddDate(0, 0, -120)

	if err := os.MkdirAll(filepath.Join(dir, "days"), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := atomicWriteJSON(filepath.Join(dir, "days", day5Start.Format("2006-01-02")+".json"), dayFile{
		SchemaVersion: 1,
		Date:          day5Start.Format("2006-01-02"),
		Projects: map[string]status.DayCounters{
			"proj-health": {OperationalSamples: 100, MajorOutageSamples: 2},
		},
	}); err != nil {
		t.Fatal(err)
	}
	var incs []status.Incident
	incs = append(incs, status.Incident{
		ID: "inc-open-ancient", ProjectID: "proj-pn", ProjectName: "Project PN", Status: status.IncidentOpen, Severity: status.StatePartialOutage, PeakSeverity: status.StatePartialOutage, StartedAt: oldOpenStart,
	})
	incs = append(incs, status.Incident{
		ID: "inc-resolved-expired", ProjectID: "proj-health", ProjectName: "Health", Status: status.IncidentResolved, Severity: status.StatePartialOutage, PeakSeverity: status.StatePartialOutage, StartedAt: oldEnd.Add(-time.Hour), EndedAt: &oldEnd,
	})
	incs = append(incs, status.Incident{
		ID: "inc-resolved-day5-bar", ProjectID: "proj-health", ProjectName: "Health", Status: status.IncidentResolved, Severity: status.StateMajorOutage, PeakSeverity: status.StateMajorOutage, StartedAt: day5Start, EndedAt: &day5End, DurationSeconds: 300,
	})
	for i := 0; i < 1005; i++ {
		endAt := now.Add(-time.Duration(i+1) * time.Minute)
		if i >= 999 {
			endAt = day5Start.Add(-time.Duration(i-998) * time.Hour)
		}
		incs = append(incs, status.Incident{
			ID: fmt.Sprintf("inc-res-%04d", i), ProjectID: "proj-blog", ProjectName: "Blog", Status: status.IncidentResolved, Severity: status.StateMajorOutage, PeakSeverity: status.StateMajorOutage, StartedAt: endAt.Add(-time.Minute), EndedAt: &endAt, DurationSeconds: 60,
		})
	}
	if err := atomicWriteJSON(filepath.Join(dir, "incidents.json"), incidentsFile{SchemaVersion: 1, Incidents: incs}); err != nil {
		t.Fatal(err)
	}

	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatal(err)
	}

	internalOpen := 0
	internalResolved := 0
	hasHealthDay5Internal := false
	for _, inc := range st.incidents {
		if inc.ID == "inc-resolved-expired" {
			t.Fatal("expected resolved incident older than 90d pruned from internal store")
		}
		if inc.ID == "inc-resolved-day5-bar" {
			hasHealthDay5Internal = true
		}
		if inc.Status == status.IncidentOpen {
			internalOpen++
		} else {
			internalResolved++
		}
	}
	if internalOpen != 1 || internalResolved != maxResolvedIncidents || !hasHealthDay5Internal {
		t.Fatalf("expected internal store 1 open + %d resolved (incl. day5 health), got open=%d resolved=%d day5=%v", maxResolvedIncidents, internalOpen, internalResolved, hasHealthDay5Internal)
	}

	snap := st.Snapshot(now)
	if snap.HistoryETag == "" {
		t.Fatal("expected non-empty HistoryETag")
	}
	hasOpenAncient := false
	publicResolvedCount := 0
	for _, inc := range snap.Incidents {
		if inc.ID == "inc-open-ancient" {
			hasOpenAncient = true
		}
		if inc.ID == "inc-resolved-day5-bar" {
			t.Fatal("expected older resolved incident past latest 20 omitted from public Incidents slice")
		}
		if inc.Status == status.IncidentResolved {
			publicResolvedCount++
		}
	}
	if !hasOpenAncient {
		t.Fatal("expected open incident older than 90d to never be pruned")
	}
	if publicResolvedCount != maxPublicResolvedIncidents {
		t.Fatalf("expected public resolved incidents capped at %d, got %d", maxPublicResolvedIncidents, publicResolvedCount)
	}
	if gotBar := snap.Projects[1].Days[84].Status; gotBar != status.DayStatusMajorOutage {
		t.Fatalf("expected day -5 bar for proj-health to still render major_outage from retained PVC history, got %s", gotBar)
	}
}

func TestStore_OnUpdateCallbackInvokedUnlocked(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	st, err := Open(dir, projects, logger, Options{StaleAfter: 75 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	if st.StaleAfter() != 75*time.Second {
		t.Fatalf("expected StaleAfter=75s, got %v", st.StaleAfter())
	}

	callbackCalls := 0
	var seenTag string
	st.SetOnUpdate(func(ts time.Time) {
		callbackCalls++
		snap := st.Snapshot(ts)
		seenTag = snap.HistoryETag
	})

	t0 := time.Now().UTC()
	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateOperational},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0); err != nil {
		t.Fatal(err)
	}
	if callbackCalls != 1 || seenTag == "" {
		t.Fatalf("expected SetOnUpdate invoked once without deadlock and valid HistoryETag, calls=%d tag=%q", callbackCalls, seenTag)
	}
}

func TestStore_ConcurrentRecordPollSnapshotAndFlush(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	st, err := Open(dir, projects, logger, Options{})
	if err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	wg.Add(3)
	go func() {
		defer wg.Done()
		base := time.Now().UTC()
		for i := 0; i < 20; i++ {
			state := status.StateOperational
			if i%4 == 1 || i%4 == 2 {
				state = status.StatePartialOutage
			}
			if err := st.RecordPoll([]ProjectSample{
				{ProjectID: "proj-pn", LiveState: state},
				{ProjectID: "proj-health", LiveState: status.StateOperational},
				{ProjectID: "proj-blog", LiveState: status.StateOperational},
			}, base.Add(time.Duration(i)*time.Second)); err != nil {
				t.Errorf("RecordPoll: %v", err)
			}
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 40; i++ {
			_ = st.Snapshot(time.Now().UTC())
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 15; i++ {
			if err := st.Flush(time.Now().UTC()); err != nil {
				t.Errorf("Flush: %v", err)
			}
		}
	}()
	wg.Wait()
}

func TestStore_RecordPollInvokesOnUpdateEvenWhenDiskFlushFails(t *testing.T) {
	dir := t.TempDir()
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	projects := testProjects()
	st, err := Open(dir, projects, logger, Options{ConfirmSamples: 2, ResolveSamples: 2})
	if err != nil {
		t.Fatal(err)
	}

	var cbCount int
	var lastProjStatus string
	var lastIncSeverity string
	st.SetOnUpdate(func(ts time.Time) {
		cbCount++
		snap := st.Snapshot(ts)
		lastProjStatus = snap.Projects[0].Status
		if len(snap.Incidents) > 0 {
			lastIncSeverity = snap.Incidents[0].Severity
		}
	})

	t0 := time.Now().UTC()
	if err := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StatePartialOutage},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0); err != nil {
		t.Fatal(err)
	}
	if cbCount != 1 {
		t.Fatalf("expected callback count 1, got %d", cbCount)
	}

	if err := os.Mkdir(filepath.Join(dir, "incidents.json.tmp"), 0o700); err != nil {
		t.Fatal(err)
	}
	err2 := st.RecordPoll([]ProjectSample{
		{ProjectID: "proj-pn", LiveState: status.StateMajorOutage},
		{ProjectID: "proj-health", LiveState: status.StateOperational},
		{ProjectID: "proj-blog", LiveState: status.StateOperational},
	}, t0.Add(30*time.Second))
	if err2 == nil {
		t.Fatal("expected RecordPoll to return disk flush error when incidents.json.tmp is a directory")
	}
	if cbCount != 2 || lastProjStatus != status.StateMajorOutage || lastIncSeverity != status.StateMajorOutage {
		t.Fatalf("expected onUpdate callback to fire with live RAM major_outage despite flush error: cbCount=%d proj=%s inc=%s", cbCount, lastProjStatus, lastIncSeverity)
	}
}
