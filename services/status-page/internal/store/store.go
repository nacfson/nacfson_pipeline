package store

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"nacfson_pipeline/services/status-page/internal/status"
)

const (
	schemaVersion              = 1
	retentionDays              = 90
	maxResolvedIncidents       = 1000
	maxPublicResolvedIncidents = 20
	defaultStaleAfter          = 90 * time.Second
)

type Options struct {
	ConfirmSamples int
	ResolveSamples int
	StaleAfter     time.Duration
}

type stateFile struct {
	SchemaVersion int                            `json:"schema_version"`
	UpdatedAt     time.Time                      `json:"updated_at"`
	Projects      map[string]status.ProjectState `json:"projects"`
}

type dayFile struct {
	SchemaVersion int                           `json:"schema_version"`
	Date          string                        `json:"date"`
	Projects      map[string]status.DayCounters `json:"projects"`
}

type incidentsFile struct {
	SchemaVersion int               `json:"schema_version"`
	Incidents     []status.Incident `json:"incidents"`
}

type Store struct {
	mu             sync.RWMutex
	dataDir        string
	daysDir        string
	projects       []status.ProjectConfig
	projectNames   map[string]string
	logger         *slog.Logger
	opts           Options
	ready          bool
	state          stateFile
	incidents      []status.Incident
	days           map[string]map[string]status.DayCounters
	dirtyDays      map[string]struct{}
	stateDirty     bool
	incidentsDirty bool
	currentDay     string
	sampleTicks    int
	onUpdate       func(time.Time)
}

func Open(dataDir string, projects []status.ProjectConfig, logger *slog.Logger, opts Options) (*Store, error) {
	if strings.TrimSpace(dataDir) == "" {
		return nil, errors.New("dataDir is required")
	}
	if logger == nil {
		logger = slog.Default()
	}
	if opts.ConfirmSamples < 1 {
		opts.ConfirmSamples = 2
	}
	if opts.ResolveSamples < 1 {
		opts.ResolveSamples = 2
	}
	if opts.StaleAfter <= 0 {
		opts.StaleAfter = defaultStaleAfter
	}

	daysDir := filepath.Join(dataDir, "days")
	if err := os.MkdirAll(daysDir, 0o750); err != nil {
		return nil, fmt.Errorf("create days directory: %w", err)
	}

	projectNames := make(map[string]string, len(projects))
	for _, p := range projects {
		projectNames[p.ID] = p.Name
	}

	s := &Store{
		dataDir:      dataDir,
		daysDir:      daysDir,
		projects:     projects,
		projectNames: projectNames,
		logger:       logger,
		opts:         opts,
		days:         make(map[string]map[string]status.DayCounters),
		dirtyDays:    make(map[string]struct{}),
		currentDay:   time.Now().UTC().Format("2006-01-02"),
	}

	if err := s.initFromDisk(time.Now().UTC()); err != nil {
		return nil, err
	}
	return s, nil
}

func (s *Store) initFromDisk(now time.Time) error {
	now = now.UTC()
	s.removeTempFiles(s.dataDir)
	s.removeTempFiles(s.daysDir)

	s.state = s.loadOrInitState(now)
	s.incidents = s.loadOrInitIncidents(now)
	s.loadDaysFromDisk(now)

	reconciled := s.reconcileStateAndIncidentsLocked()
	s.pruneLocked(now)
	if reconciled {
		if err := s.writeIncidentsLocked(); err != nil {
			return err
		}
		if err := s.writeStateLocked(now); err != nil {
			return err
		}
	}
	s.ready = true
	return nil
}

func (s *Store) Ready() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.ready
}

func (s *Store) StaleAfter() time.Duration {
	return s.opts.StaleAfter
}

func (s *Store) SetOnUpdate(fn func(time.Time)) {
	s.mu.Lock()
	s.onUpdate = fn
	s.mu.Unlock()
}

func (s *Store) removeTempFiles(dir string) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		if strings.HasSuffix(entry.Name(), ".tmp") {
			_ = os.Remove(filepath.Join(dir, entry.Name()))
		}
	}
}

func (s *Store) quarantineFile(path string, reason string, err error) {
	quarantinePath := fmt.Sprintf("%s.corrupt.%d", path, time.Now().UTC().UnixNano())
	if renErr := os.Rename(path, quarantinePath); renErr != nil {
		s.logger.Error("failed to quarantine corrupt json file", "path", path, "reason", reason, "error", renErr)
		return
	}
	s.logger.Error("quarantined corrupt json file", "path", path, "quarantined_to", quarantinePath, "reason", reason, "error", err)
}

func (s *Store) loadOrInitState(now time.Time) stateFile {
	path := filepath.Join(s.dataDir, "state.json")
	sf := stateFile{
		SchemaVersion: schemaVersion,
		UpdatedAt:     now,
		Projects:      make(map[string]status.ProjectState, len(s.projects)),
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		if !os.IsNotExist(err) {
			s.quarantineFile(path, "read_error", err)
		}
		s.ensureConfiguredProjects(&sf)
		return sf
	}
	var loaded stateFile
	if err := json.Unmarshal(raw, &loaded); err != nil || loaded.SchemaVersion != schemaVersion {
		s.quarantineFile(path, "invalid_state_json", err)
		s.ensureConfiguredProjects(&sf)
		return sf
	}
	if loaded.Projects == nil {
		loaded.Projects = make(map[string]status.ProjectState, len(s.projects))
	}
	s.ensureConfiguredProjects(&loaded)
	return loaded
}

func (s *Store) ensureConfiguredProjects(sf *stateFile) {
	for _, p := range s.projects {
		if ps, ok := sf.Projects[p.ID]; !ok {
			sf.Projects[p.ID] = status.ProjectState{
				ConfirmedState: status.StateUnknown,
				LiveState:      status.StateUnknown,
			}
		} else {
			if ps.ConfirmedState == "" {
				ps.ConfirmedState = status.StateUnknown
			}
			if ps.LiveState == "" {
				ps.LiveState = status.StateUnknown
			}
			sf.Projects[p.ID] = ps
		}
	}
}

func (s *Store) loadOrInitIncidents(now time.Time) []status.Incident {
	path := filepath.Join(s.dataDir, "incidents.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		if !os.IsNotExist(err) {
			s.quarantineFile(path, "read_error", err)
		}
		return nil
	}
	var loaded incidentsFile
	if err := json.Unmarshal(raw, &loaded); err != nil || loaded.SchemaVersion != schemaVersion {
		s.quarantineFile(path, "invalid_incidents_json", err)
		return nil
	}
	return loaded.Incidents
}

func (s *Store) loadDaysFromDisk(now time.Time) {
	entries, err := os.ReadDir(s.daysDir)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		if strings.Contains(entry.Name(), ".corrupt.") {
			continue
		}
		path := filepath.Join(s.daysDir, entry.Name())
		dateKey := strings.TrimSuffix(entry.Name(), ".json")
		if _, parseErr := time.Parse("2006-01-02", dateKey); parseErr != nil {
			continue
		}
		raw, readErr := os.ReadFile(path)
		if readErr != nil {
			s.quarantineFile(path, "read_error", readErr)
			continue
		}
		var df dayFile
		if unmErr := json.Unmarshal(raw, &df); unmErr != nil || df.SchemaVersion != schemaVersion || df.Date != dateKey {
			s.quarantineFile(path, "invalid_day_json", unmErr)
			continue
		}
		if df.Projects == nil {
			df.Projects = make(map[string]status.DayCounters)
		}
		s.days[dateKey] = df.Projects
	}
	_ = now
}

func (s *Store) reconcileStateAndIncidentsLocked() bool {
	changed := false
	openByProject := make(map[string][]*status.Incident)
	for i := range s.incidents {
		if s.incidents[i].Status == status.IncidentOpen {
			openByProject[s.incidents[i].ProjectID] = append(openByProject[s.incidents[i].ProjectID], &s.incidents[i])
		}
	}

	activeMap := make(map[string]*status.Incident)
	for projID, list := range openByProject {
		sort.Slice(list, func(i, j int) bool {
			if list[i].StartedAt.Equal(list[j].StartedAt) {
				return list[i].ID < list[j].ID
			}
			return list[i].StartedAt.Before(list[j].StartedAt)
		})
		newest := list[len(list)-1]
		for _, older := range list[:len(list)-1] {
			endAt := newest.StartedAt.UTC()
			dur := int64(endAt.Sub(older.StartedAt).Seconds())
			if dur < 0 {
				dur = 0
			}
			older.Status = status.IncidentResolved
			older.EndedAt = &endAt
			older.DurationSeconds = dur
			if len(older.Transitions) == 0 {
				older.Transitions = append(older.Transitions, status.Transition{At: older.StartedAt.UTC(), State: status.FallbackIncidentSeverity(*older)})
			}
			older.Transitions = append(older.Transitions, status.Transition{At: endAt, State: status.StateOperational})
			changed = true
		}
		activeMap[projID] = newest
	}

	for _, cfg := range s.projects {
		ps := s.state.Projects[cfg.ID]
		if openInc, hasOpen := activeMap[cfg.ID]; hasOpen {
			if ps.ActiveIncidentID != openInc.ID {
				ps.ActiveIncidentID = openInc.ID
				ps.ConfirmedState = openInc.Severity
				started := openInc.StartedAt.UTC()
				ps.StateSince = &started
				status.ClearPending(&ps)
				s.state.Projects[cfg.ID] = ps
				changed = true
			} else if ps.ConfirmedState != openInc.Severity {
				ps.ConfirmedState = openInc.Severity
				if ps.PendingBucket == status.BucketOperational {
					status.ClearPending(&ps)
				}
				s.state.Projects[cfg.ID] = ps
				changed = true
			}
		} else if ps.ActiveIncidentID != "" || ps.ConfirmedState == status.StatePartialOutage || ps.ConfirmedState == status.StateMajorOutage {
			ps.ActiveIncidentID = ""
			ps.ConfirmedState = status.StateOperational
			status.ClearPending(&ps)
			if ps.LastSampleAt != nil {
				t := ps.LastSampleAt.UTC()
				ps.StateSince = &t
			} else {
				ps.StateSince = nil
			}
			s.state.Projects[cfg.ID] = ps
			changed = true
		}
	}
	return changed
}

func (s *Store) RecordPoll(samples []ProjectSample, tickAt time.Time) error {
	s.mu.Lock()
	mutated, err := s.recordPollLocked(samples, tickAt)
	cb := s.onUpdate
	s.mu.Unlock()
	if mutated && cb != nil {
		cb(tickAt.UTC())
	}
	return err
}

func (s *Store) recordPollLocked(samples []ProjectSample, tickAt time.Time) (bool, error) {
	tickAt = tickAt.UTC()
	dayKey := tickAt.Format("2006-01-02")
	mutated := false

	if s.currentDay != "" && dayKey != s.currentDay {
		if err := s.flushDirtyDaysLocked(); err != nil {
			return false, err
		}
		s.pruneLocked(tickAt)
		s.currentDay = dayKey
		mutated = true
	} else if s.currentDay == "" {
		s.currentDay = dayKey
	}

	dayMap, ok := s.days[dayKey]
	if !ok {
		dayMap = make(map[string]status.DayCounters, len(s.projects))
		s.days[dayKey] = dayMap
	}

	existingIDs := make(map[string]struct{}, len(s.incidents))
	openIndexByProject := make(map[string]int)
	for i := range s.incidents {
		existingIDs[s.incidents[i].ID] = struct{}{}
		if s.incidents[i].Status == status.IncidentOpen {
			openIndexByProject[s.incidents[i].ProjectID] = i
		}
	}

	cfgByID := make(map[string]status.ProjectConfig, len(s.projects))
	for _, cfg := range s.projects {
		cfgByID[cfg.ID] = cfg
	}

	transitionOccurred := false
	pendingChanged := false

	for _, sample := range samples {
		cfg, knownProj := cfgByID[sample.ProjectID]
		if !knownProj {
			continue
		}
		mutated = true

		c := dayMap[sample.ProjectID]
		switch sample.LiveState {
		case status.StateOperational:
			c.OperationalSamples++
		case status.StatePartialOutage:
			c.PartialOutageSamples++
		case status.StateMajorOutage:
			c.MajorOutageSamples++
		default:
			c.UnknownSamples++
		}
		if sample.RestartDelta > 0 {
			c.Restarts += sample.RestartDelta
		}
		dayMap[sample.ProjectID] = c
		s.dirtyDays[dayKey] = struct{}{}

		ps := s.state.Projects[sample.ProjectID]
		var openInc *status.Incident
		if idx, hasOpen := openIndexByProject[sample.ProjectID]; hasOpen {
			openInc = &s.incidents[idx]
		}

		res := status.ApplySample(
			cfg,
			&ps,
			openInc,
			sample.LiveState,
			tickAt,
			s.opts.ConfirmSamples,
			s.opts.ResolveSamples,
			existingIDs,
		)
		s.state.Projects[sample.ProjectID] = ps

		if res.NewIncident != nil {
			s.incidents = append(s.incidents, *res.NewIncident)
			existingIDs[res.NewIncident.ID] = struct{}{}
			openIndexByProject[sample.ProjectID] = len(s.incidents) - 1
			s.incidentsDirty = true
			transitionOccurred = true
		}
		if res.IncidentChanged {
			s.incidentsDirty = true
			transitionOccurred = true
		}
		if res.PendingChanged {
			pendingChanged = true
		}
		if sample.LiveState != status.StateUnknown {
			s.stateDirty = true
		}
	}

	s.sampleTicks++
	s.pruneIncidentsLocked(tickAt)

	if s.incidentsDirty {
		if err := s.writeIncidentsLocked(); err != nil {
			return mutated, err
		}
		s.incidentsDirty = false
	}

	if transitionOccurred || pendingChanged || (s.stateDirty && s.sampleTicks%2 == 0) {
		if err := s.writeStateLocked(tickAt); err != nil {
			return mutated, err
		}
		s.stateDirty = false
	}

	if transitionOccurred || s.sampleTicks%2 == 0 {
		if err := s.flushDirtyDaysLocked(); err != nil {
			return mutated, err
		}
	}
	return mutated, nil
}

type ProjectSample struct {
	ProjectID    string
	LiveState    string
	RestartDelta int
}

func (s *Store) Flush(now time.Time) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	now = now.UTC()
	if s.incidentsDirty {
		if err := s.writeIncidentsLocked(); err != nil {
			return err
		}
		s.incidentsDirty = false
	}
	if s.stateDirty {
		if err := s.writeStateLocked(now); err != nil {
			return err
		}
		s.stateDirty = false
	}
	return s.flushDirtyDaysLocked()
}

func (s *Store) flushDirtyDaysLocked() error {
	dates := make([]string, 0, len(s.dirtyDays))
	for date := range s.dirtyDays {
		dates = append(dates, date)
	}
	sort.Strings(dates)
	for _, date := range dates {
		dayMap := s.days[date]
		if dayMap == nil {
			dayMap = make(map[string]status.DayCounters)
		}
		df := dayFile{
			SchemaVersion: schemaVersion,
			Date:          date,
			Projects:      dayMap,
		}
		path := filepath.Join(s.daysDir, date+".json")
		if err := atomicWriteJSON(path, df); err != nil {
			return fmt.Errorf("write day %s: %w", date, err)
		}
		delete(s.dirtyDays, date)
	}
	return nil
}

func (s *Store) writeIncidentsLocked() error {
	list := s.incidents
	if list == nil {
		list = []status.Incident{}
	}
	return atomicWriteJSON(filepath.Join(s.dataDir, "incidents.json"), incidentsFile{
		SchemaVersion: schemaVersion,
		Incidents:     list,
	})
}

func (s *Store) writeStateLocked(now time.Time) error {
	s.state.SchemaVersion = schemaVersion
	s.state.UpdatedAt = now.UTC()
	return atomicWriteJSON(filepath.Join(s.dataDir, "state.json"), s.state)
}

func (s *Store) pruneLocked(now time.Time) {
	now = now.UTC()
	today := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	cutoffDay := today.AddDate(0, 0, -(retentionDays - 1))

	for dateKey := range s.days {
		parsed, err := time.Parse("2006-01-02", dateKey)
		if err != nil {
			continue
		}
		if parsed.Before(cutoffDay) {
			delete(s.days, dateKey)
			delete(s.dirtyDays, dateKey)
			_ = os.Remove(filepath.Join(s.daysDir, dateKey+".json"))
		}
	}

	entries, err := os.ReadDir(s.daysDir)
	if err == nil {
		for _, entry := range entries {
			if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") || strings.Contains(entry.Name(), ".corrupt.") {
				continue
			}
			dateKey := strings.TrimSuffix(entry.Name(), ".json")
			parsed, parseErr := time.Parse("2006-01-02", dateKey)
			if parseErr != nil {
				continue
			}
			if parsed.Before(cutoffDay) {
				_ = os.Remove(filepath.Join(s.daysDir, entry.Name()))
			}
		}
	}

	s.pruneIncidentsLocked(now)
}

func (s *Store) pruneIncidentsLocked(now time.Time) {
	if len(s.incidents) == 0 {
		return
	}
	cutoff := now.UTC().AddDate(0, 0, -retentionDays)
	open := make([]status.Incident, 0)
	resolved := make([]status.Incident, 0, len(s.incidents))
	for _, inc := range s.incidents {
		if inc.Status == status.IncidentOpen {
			open = append(open, inc)
			continue
		}
		if inc.EndedAt != nil && inc.EndedAt.Before(cutoff) {
			s.incidentsDirty = true
			continue
		}
		resolved = append(resolved, inc)
	}
	if len(resolved) > maxResolvedIncidents {
		sort.SliceStable(resolved, func(i, j int) bool {
			return resolved[i].StartedAt.After(resolved[j].StartedAt)
		})
		resolved = resolved[:maxResolvedIncidents]
		s.incidentsDirty = true
	}
	kept := make([]status.Incident, 0, len(open)+len(resolved))
	kept = append(kept, open...)
	kept = append(kept, resolved...)
	s.incidents = kept
}

func (s *Store) Snapshot(now time.Time) status.PublicSnapshot {
	s.mu.RLock()
	defer s.mu.RUnlock()

	now = now.UTC()
	today := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	windowStart := today.AddDate(0, 0, -(retentionDays - 1))

	var minSample *time.Time
	missingAnySample := false
	topStale := false

	outProjects := make([]status.PublicProject, 0, len(s.projects))
	for _, cfg := range s.projects {
		ps := s.state.Projects[cfg.ID]
		pStale := true
		if ps.LastSampleAt != nil {
			t := ps.LastSampleAt.UTC()
			pStale = now.Sub(t) > s.opts.StaleAfter
			if !missingAnySample && (minSample == nil || t.Before(*minSample)) {
				ts := t
				minSample = &ts
			}
		} else {
			missingAnySample = true
		}
		if pStale {
			topStale = true
		}

		days := make([]status.PublicDay, 0, retentionDays)
		sumOp := 0
		sumKnown := 0

		for i := 0; i < retentionDays; i++ {
			d := windowStart.AddDate(0, 0, i)
			dateKey := d.Format("2006-01-02")
			var counters status.DayCounters
			if dayMap, ok := s.days[dateKey]; ok {
				counters = dayMap[cfg.ID]
			}
			known := counters.OperationalSamples + counters.PartialOutageSamples + counters.MajorOutageSamples
			sumOp += counters.OperationalSamples
			sumKnown += known

			dayStatus, dayPct := status.DayStatusForProject(d, counters, cfg.ID, s.incidents, now)
			days = append(days, status.PublicDay{
				Date:      dateKey,
				Status:    dayStatus,
				UptimePct: dayPct,
			})
		}

		liveStatus := ps.LiveState
		if liveStatus == "" {
			liveStatus = status.StateUnknown
		}

		outProjects = append(outProjects, status.PublicProject{
			ID:          cfg.ID,
			Name:        cfg.Name,
			URL:         cfg.URL,
			Status:      liveStatus,
			Stale:       pStale,
			Uptime90Pct: status.RoundPct(sumOp, sumKnown),
			Days:        days,
		})
	}

	if missingAnySample {
		minSample = nil
	}

	openOut := make([]status.PublicIncident, 0)
	resolvedOut := make([]status.PublicIncident, 0, len(s.incidents))
	for _, inc := range s.incidents {
		sev := inc.PeakSeverity
		if sev == "" {
			sev = inc.Severity
		}
		dur := inc.DurationSeconds
		var endedPtr *time.Time
		if inc.Status == status.IncidentOpen {
			liveDur := int64(now.Sub(inc.StartedAt).Seconds())
			if liveDur < 0 {
				liveDur = 0
			}
			dur = liveDur
		} else if inc.EndedAt != nil {
			t := inc.EndedAt.UTC()
			endedPtr = &t
		}
		pub := status.PublicIncident{
			ID:              inc.ID,
			ProjectID:       inc.ProjectID,
			ProjectName:     inc.ProjectName,
			Status:          inc.Status,
			Severity:        sev,
			StartedAt:       inc.StartedAt.UTC(),
			EndedAt:         endedPtr,
			DurationSeconds: dur,
		}
		if inc.Status == status.IncidentOpen {
			openOut = append(openOut, pub)
		} else {
			resolvedOut = append(resolvedOut, pub)
		}
	}

	sortPublicIncidents := func(list []status.PublicIncident) {
		sort.SliceStable(list, func(i, j int) bool {
			if list[i].StartedAt.Equal(list[j].StartedAt) {
				return list[i].ID > list[j].ID
			}
			return list[i].StartedAt.After(list[j].StartedAt)
		})
	}
	sortPublicIncidents(resolvedOut)
	if len(resolvedOut) > maxPublicResolvedIncidents {
		resolvedOut = resolvedOut[:maxPublicResolvedIncidents]
	}

	outIncidents := make([]status.PublicIncident, 0, len(openOut)+len(resolvedOut))
	outIncidents = append(outIncidents, openOut...)
	outIncidents = append(outIncidents, resolvedOut...)
	sortPublicIncidents(outIncidents)

	bannerStatus := status.ComputeBannerStatus(s.projects, s.state.Projects)
	if bannerStatus == status.StateUnknown {
		topStale = true
	}

	historyETag := status.ComputeHistoryETag(outProjects)

	return status.PublicSnapshot{
		Status:       bannerStatus,
		Stale:        topStale,
		GeneratedAt:  now,
		LastSampleAt: minSample,
		HistoryETag:  historyETag,
		WindowDays:   retentionDays,
		Projects:     outProjects,
		Incidents:    outIncidents,
	}
}

func atomicWriteJSON(path string, v any) error {
	payload, err := json.Marshal(v)
	if err != nil {
		return err
	}
	payload = append(payload, '\n')

	tmpPath := path + ".tmp"
	f, err := os.OpenFile(tmpPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	if _, err := f.Write(payload); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return err
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	if err := os.Rename(tmpPath, path); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	return syncDir(filepath.Dir(path))
}

func syncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}
