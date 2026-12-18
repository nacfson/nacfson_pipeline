package status

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"nacfson_pipeline/services/status-page/internal/kube"
)

const (
	StateOperational   = "operational"
	StatePartialOutage = "partial_outage"
	StateMajorOutage   = "major_outage"
	StateUnknown       = "unknown"

	DayStatusNoData        = "no_data"
	DayStatusOperational   = "operational"
	DayStatusPartialOutage = "partial_outage"
	DayStatusMajorOutage   = "major_outage"

	BucketNonOperational = "non_operational"
	BucketOperational    = "operational"

	IncidentOpen     = "open"
	IncidentResolved = "resolved"
)

type ProjectConfig struct {
	ID        string   `json:"id"`
	Name      string   `json:"name"`
	Namespace string   `json:"namespace"`
	URL       string   `json:"url"`
	Workloads []string `json:"workloads"`
}

type ProjectState struct {
	ConfirmedState      string       `json:"confirmed_state"`
	LiveState           string       `json:"live_state"`
	StateSince          *time.Time   `json:"state_since"`
	PendingBucket       string       `json:"pending_bucket"`
	PendingCount        int          `json:"pending_count"`
	PendingSince        *time.Time   `json:"pending_since"`
	PendingPeakSeverity string       `json:"pending_peak_severity"`
	PendingFirstState   string       `json:"pending_first_state,omitempty"`
	PendingTransitions  []Transition `json:"pending_transitions,omitempty"`
	ActiveIncidentID    string       `json:"active_incident_id"`
	LastSampleAt        *time.Time   `json:"last_sample_at"`
}

type DayCounters struct {
	OperationalSamples   int `json:"operational_samples"`
	PartialOutageSamples int `json:"partial_outage_samples"`
	MajorOutageSamples   int `json:"major_outage_samples"`
	UnknownSamples       int `json:"unknown_samples"`
	Restarts             int `json:"restarts"`
}

type Transition struct {
	At    time.Time `json:"at"`
	State string    `json:"state"`
}

type Incident struct {
	ID              string       `json:"id"`
	ProjectID       string       `json:"project_id"`
	ProjectName     string       `json:"project_name"`
	Status          string       `json:"status"`
	Severity        string       `json:"severity"`
	PeakSeverity    string       `json:"peak_severity"`
	StartedAt       time.Time    `json:"started_at"`
	EndedAt         *time.Time   `json:"ended_at"`
	DurationSeconds int64        `json:"duration_seconds"`
	Transitions     []Transition `json:"transitions"`
}

type PublicDay struct {
	Date      string   `json:"date"`
	Status    string   `json:"status"`
	UptimePct *float64 `json:"uptime_pct"`
}

type PublicProject struct {
	ID          string      `json:"id"`
	Name        string      `json:"name"`
	URL         string      `json:"url"`
	Status      string      `json:"status"`
	Stale       bool        `json:"stale"`
	Uptime90Pct *float64    `json:"uptime_90d_pct"`
	Days        []PublicDay `json:"days"`
}

type PublicIncident struct {
	ID              string     `json:"id"`
	ProjectID       string     `json:"project_id"`
	ProjectName     string     `json:"project_name"`
	Status          string     `json:"status"`
	Severity        string     `json:"severity"`
	StartedAt       time.Time  `json:"started_at"`
	EndedAt         *time.Time `json:"ended_at"`
	DurationSeconds int64      `json:"duration_seconds"`
}

type PublicLiveProject struct {
	ID          string    `json:"id"`
	Name        string    `json:"name"`
	URL         string    `json:"url"`
	Status      string    `json:"status"`
	Stale       bool      `json:"stale"`
	Uptime90Pct *float64  `json:"uptime_90d_pct"`
	Today       PublicDay `json:"today"`
}

type PublicLiveSnapshot struct {
	Status       string              `json:"status"`
	Stale        bool                `json:"stale"`
	GeneratedAt  time.Time           `json:"generated_at"`
	LastSampleAt *time.Time          `json:"last_sample_at"`
	HistoryETag  string              `json:"history_etag"`
	WindowDays   int                 `json:"window_days"`
	Projects     []PublicLiveProject `json:"projects"`
	Incidents    []PublicIncident    `json:"incidents"`
}

type PublicSnapshot struct {
	Status       string           `json:"status"`
	Stale        bool             `json:"stale"`
	GeneratedAt  time.Time        `json:"generated_at"`
	LastSampleAt *time.Time       `json:"last_sample_at"`
	HistoryETag  string           `json:"history_etag"`
	WindowDays   int              `json:"window_days"`
	Projects     []PublicProject  `json:"projects"`
	Incidents    []PublicIncident `json:"incidents"`
}

func ComputeHistoryETag(projects []PublicProject) string {
	h := sha256.New()
	for _, p := range projects {
		_, _ = h.Write([]byte(p.ID))
		_, _ = h.Write([]byte{0})
		_, _ = h.Write([]byte(p.Name))
		_, _ = h.Write([]byte{0})
		_, _ = h.Write([]byte(p.URL))
		_, _ = h.Write([]byte{0})
		_, _ = h.Write([]byte(strconv.Itoa(len(p.Days))))
		_, _ = h.Write([]byte{0})
		for i, d := range p.Days {
			_, _ = h.Write([]byte(d.Date))
			_, _ = h.Write([]byte{0})
			_, _ = h.Write([]byte(d.Status))
			_, _ = h.Write([]byte{0})
			if i < len(p.Days)-1 {
				if d.UptimePct == nil {
					_, _ = h.Write([]byte("nil"))
				} else {
					_, _ = h.Write([]byte(fmt.Sprintf("%.2f", *d.UptimePct)))
				}
				_, _ = h.Write([]byte{0})
			}
		}
		_, _ = h.Write([]byte{'\n'})
	}
	sum := h.Sum(nil)
	return "h-" + hex.EncodeToString(sum[:8])
}

func BuildLiveSnapshot(full PublicSnapshot) PublicLiveSnapshot {
	historyETag := full.HistoryETag
	if historyETag == "" {
		historyETag = ComputeHistoryETag(full.Projects)
	}
	projects := make([]PublicLiveProject, 0, len(full.Projects))
	for _, p := range full.Projects {
		today := PublicDay{Status: DayStatusNoData}
		if len(p.Days) > 0 {
			today = p.Days[len(p.Days)-1]
		}
		projects = append(projects, PublicLiveProject{
			ID:          p.ID,
			Name:        p.Name,
			URL:         p.URL,
			Status:      p.Status,
			Stale:       p.Stale,
			Uptime90Pct: p.Uptime90Pct,
			Today:       today,
		})
	}
	incidents := full.Incidents
	if incidents == nil {
		incidents = []PublicIncident{}
	}
	return PublicLiveSnapshot{
		Status:       full.Status,
		Stale:        full.Stale,
		GeneratedAt:  full.GeneratedAt,
		LastSampleAt: full.LastSampleAt,
		HistoryETag:  historyETag,
		WindowDays:   full.WindowDays,
		Projects:     projects,
		Incidents:    incidents,
	}
}

func LoadProjectsConfig(path string) ([]ProjectConfig, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read projects config: %w", err)
	}
	var projects []ProjectConfig
	if err := json.Unmarshal(raw, &projects); err != nil {
		return nil, fmt.Errorf("parse projects config: %w", err)
	}
	if len(projects) == 0 {
		return nil, errors.New("projects config must contain at least one project")
	}
	seenIDs := make(map[string]struct{}, len(projects))
	for i := range projects {
		p := &projects[i]
		p.ID = strings.TrimSpace(p.ID)
		p.Name = strings.TrimSpace(p.Name)
		p.Namespace = strings.TrimSpace(p.Namespace)
		p.URL = strings.TrimSpace(p.URL)
		if p.ID == "" || p.Name == "" || p.Namespace == "" || p.URL == "" || len(p.Workloads) == 0 {
			return nil, fmt.Errorf("project index %d has missing required field", i)
		}
		if !kube.IsValidNamespace(p.Namespace) {
			return nil, fmt.Errorf("project %q has invalid namespace %q", p.ID, p.Namespace)
		}
		parsedURL, urlErr := url.Parse(p.URL)
		if urlErr != nil || (parsedURL.Scheme != "https" && parsedURL.Scheme != "http") || parsedURL.Host == "" {
			return nil, fmt.Errorf("project %q has invalid url %q", p.ID, p.URL)
		}
		seenWorkloads := make(map[string]struct{}, len(p.Workloads))
		for wi := range p.Workloads {
			w := strings.TrimSpace(p.Workloads[wi])
			if w == "" {
				return nil, fmt.Errorf("project %q has empty workload name", p.ID)
			}
			if _, dupW := seenWorkloads[w]; dupW {
				return nil, fmt.Errorf("project %q has duplicate workload %q", p.ID, w)
			}
			seenWorkloads[w] = struct{}{}
			p.Workloads[wi] = w
		}
		if _, dup := seenIDs[p.ID]; dup {
			return nil, fmt.Errorf("duplicate project id %q", p.ID)
		}
		seenIDs[p.ID] = struct{}{}
	}
	return projects, nil
}

func PodReady(pod kube.PodSummary) bool {
	if pod.Terminating || pod.Phase != "Running" || !pod.ReadyCond || len(pod.Containers) == 0 {
		return false
	}
	for _, cs := range pod.Containers {
		if !cs.Ready {
			return false
		}
	}
	return true
}

func EvaluateProjectPods(cfg ProjectConfig, pods []kube.PodSummary) string {
	total := len(cfg.Workloads)
	if total == 0 {
		return StateUnknown
	}
	readyWorkloads := 0
	for _, workload := range cfg.Workloads {
		workloadReady := false
		for _, pod := range pods {
			if pod.AppName == workload && PodReady(pod) {
				workloadReady = true
				break
			}
		}
		if workloadReady {
			readyWorkloads++
		}
	}
	if readyWorkloads == total {
		return StateOperational
	}
	if readyWorkloads == 0 {
		return StateMajorOutage
	}
	return StatePartialOutage
}

type RestartTracker struct {
	mu      sync.Mutex
	seeded  map[string]bool
	buckets map[string]map[string]map[string]int
}

func NewRestartTracker() *RestartTracker {
	return &RestartTracker{
		seeded:  make(map[string]bool),
		buckets: make(map[string]map[string]map[string]int),
	}
}

func (rt *RestartTracker) Observe(projectID string, pods []kube.PodSummary) int {
	rt.mu.Lock()
	defer rt.mu.Unlock()

	projBuckets, ok := rt.buckets[projectID]
	if !ok {
		projBuckets = make(map[string]map[string]int)
		rt.buckets[projectID] = projBuckets
	}

	isSeeded := rt.seeded[projectID]
	currentUIDs := make(map[string]struct{}, len(pods))
	delta := 0

	for _, pod := range pods {
		if pod.UID == "" {
			continue
		}
		currentUIDs[pod.UID] = struct{}{}
		seenContainers, hadUID := projBuckets[pod.UID]
		if !hadUID {
			seenContainers = make(map[string]int, len(pod.Containers))
			projBuckets[pod.UID] = seenContainers
		}
		for _, cs := range pod.Containers {
			prev, seen := seenContainers[cs.Name]
			if isSeeded && seen && cs.RestartCount > prev {
				delta += cs.RestartCount - prev
			}
			seenContainers[cs.Name] = cs.RestartCount
		}
	}

	for uid := range projBuckets {
		if _, exists := currentUIDs[uid]; !exists {
			delete(projBuckets, uid)
		}
	}

	rt.seeded[projectID] = true
	return delta
}

func (rt *RestartTracker) TrackedUIDCount(projectID string) int {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	return len(rt.buckets[projectID])
}

func MaxSeverity(a, b string) string {
	if a == StateMajorOutage || b == StateMajorOutage {
		return StateMajorOutage
	}
	if a == StatePartialOutage || b == StatePartialOutage {
		return StatePartialOutage
	}
	return a
}

func FallbackIncidentSeverity(inc Incident) string {
	if inc.PeakSeverity != "" {
		return inc.PeakSeverity
	}
	if inc.Severity != "" {
		return inc.Severity
	}
	return StatePartialOutage
}

type SampleResult struct {
	NewIncident      *Incident
	IncidentChanged  bool
	IncidentResolved bool
	PendingChanged   bool
}

func ClearPending(ps *ProjectState) bool {
	changed := ps.PendingBucket != "" || ps.PendingCount != 0 || ps.PendingSince != nil || ps.PendingPeakSeverity != "" || ps.PendingFirstState != "" || len(ps.PendingTransitions) > 0
	ps.PendingBucket = ""
	ps.PendingCount = 0
	ps.PendingSince = nil
	ps.PendingPeakSeverity = ""
	ps.PendingFirstState = ""
	ps.PendingTransitions = nil
	return changed
}

func ApplySample(cfg ProjectConfig, ps *ProjectState, openInc *Incident, liveState string, tickAt time.Time, confirmSamples int, resolveSamples int, existingIDs map[string]struct{}) SampleResult {
	var res SampleResult
	if confirmSamples < 1 {
		confirmSamples = 2
	}
	if resolveSamples < 1 {
		resolveSamples = 2
	}

	if liveState == StateUnknown {
		if ps.LiveState == "" {
			ps.LiveState = StateUnknown
		}
		return res
	}

	t := tickAt.UTC()
	ps.LiveState = liveState
	ps.LastSampleAt = &t

	if openInc == nil {
		if liveState == StateOperational {
			if ps.ConfirmedState != StateOperational {
				ps.ConfirmedState = StateOperational
				ps.StateSince = &t
				res.PendingChanged = true
			}
			if ClearPending(ps) {
				res.PendingChanged = true
			}
			return res
		}

		if ps.PendingBucket != BucketNonOperational {
			ps.PendingBucket = BucketNonOperational
			ps.PendingCount = 1
			ps.PendingSince = &t
			ps.PendingPeakSeverity = liveState
			ps.PendingFirstState = liveState
			ps.PendingTransitions = []Transition{{At: t, State: liveState}}
			res.PendingChanged = true
		} else {
			ps.PendingCount++
			ps.PendingPeakSeverity = MaxSeverity(ps.PendingPeakSeverity, liveState)
			if len(ps.PendingTransitions) == 0 {
				seedAt := t
				if ps.PendingSince != nil {
					seedAt = ps.PendingSince.UTC()
				}
				seedState := ps.PendingFirstState
				if seedState == "" {
					seedState = ps.PendingPeakSeverity
				}
				if seedState == "" {
					seedState = liveState
				}
				ps.PendingTransitions = []Transition{{At: seedAt, State: seedState}}
			}
			if ps.PendingTransitions[len(ps.PendingTransitions)-1].State != liveState {
				ps.PendingTransitions = append(ps.PendingTransitions, Transition{At: t, State: liveState})
			}
			res.PendingChanged = true
		}

		if ps.PendingCount >= confirmSamples {
			startedAt := t
			if ps.PendingSince != nil {
				startedAt = ps.PendingSince.UTC()
			}
			firstState := ps.PendingFirstState
			if firstState == "" {
				firstState = ps.PendingPeakSeverity
			}
			if firstState == "" {
				firstState = liveState
			}
			transitions := make([]Transition, len(ps.PendingTransitions))
			copy(transitions, ps.PendingTransitions)
			if len(transitions) == 0 {
				transitions = []Transition{{At: startedAt, State: firstState}}
				if liveState != firstState {
					transitions = append(transitions, Transition{At: t, State: liveState})
				}
			}
			peak := MaxSeverity(ps.PendingPeakSeverity, liveState)
			id := uniqueIncidentID(startedAt, cfg.ID, existingIDs)
			newInc := &Incident{
				ID:           id,
				ProjectID:    cfg.ID,
				ProjectName:  cfg.Name,
				Status:       IncidentOpen,
				Severity:     liveState,
				PeakSeverity: peak,
				StartedAt:    startedAt,
				Transitions:  transitions,
			}
			ps.ConfirmedState = liveState
			ps.StateSince = &startedAt
			ps.ActiveIncidentID = id
			ClearPending(ps)
			res.NewIncident = newInc
			res.IncidentChanged = true
			res.PendingChanged = true
		}
		return res
	}

	if liveState == StatePartialOutage || liveState == StateMajorOutage {
		if ClearPending(ps) {
			res.PendingChanged = true
		}
		ps.ConfirmedState = liveState
		if openInc.Severity != liveState {
			openInc.Severity = liveState
			openInc.Transitions = append(openInc.Transitions, Transition{At: t, State: liveState})
			res.IncidentChanged = true
		}
		newPeak := MaxSeverity(openInc.PeakSeverity, liveState)
		if openInc.PeakSeverity != newPeak {
			openInc.PeakSeverity = newPeak
			res.IncidentChanged = true
		}
		return res
	}

	if ps.PendingBucket != BucketOperational {
		ps.PendingBucket = BucketOperational
		ps.PendingCount = 1
		ps.PendingSince = &t
		ps.PendingPeakSeverity = ""
		ps.PendingFirstState = ""
		ps.PendingTransitions = nil
		res.PendingChanged = true
	} else {
		ps.PendingCount++
		res.PendingChanged = true
	}

	if ps.PendingCount >= resolveSamples {
		endedAt := t
		if ps.PendingSince != nil {
			endedAt = ps.PendingSince.UTC()
		}
		dur := int64(endedAt.Sub(openInc.StartedAt).Seconds())
		if dur < 0 {
			dur = 0
		}
		if len(openInc.Transitions) == 0 {
			openInc.Transitions = append(openInc.Transitions, Transition{At: openInc.StartedAt.UTC(), State: FallbackIncidentSeverity(*openInc)})
		}
		openInc.Status = IncidentResolved
		openInc.EndedAt = &endedAt
		openInc.DurationSeconds = dur
		openInc.Transitions = append(openInc.Transitions, Transition{At: endedAt, State: StateOperational})
		ps.ConfirmedState = StateOperational
		ps.StateSince = &endedAt
		ps.ActiveIncidentID = ""
		ClearPending(ps)
		res.IncidentChanged = true
		res.IncidentResolved = true
		res.PendingChanged = true
	}
	return res
}

func uniqueIncidentID(startedAt time.Time, projectID string, existingIDs map[string]struct{}) string {
	base := fmt.Sprintf("inc-%s-%s", startedAt.UTC().Format("20060102T150405Z"), projectID)
	if existingIDs == nil {
		return base
	}
	if _, exists := existingIDs[base]; !exists {
		return base
	}
	for n := 2; ; n++ {
		candidate := fmt.Sprintf("%s-%d", base, n)
		if _, exists := existingIDs[candidate]; !exists {
			return candidate
		}
	}
}

func ComputeBannerStatus(projects []ProjectConfig, states map[string]ProjectState) string {
	knownCount := 0
	allOperational := true
	allMajor := true
	for _, cfg := range projects {
		ps, ok := states[cfg.ID]
		if !ok || ps.LiveState == "" || ps.LiveState == StateUnknown {
			continue
		}
		knownCount++
		if ps.LiveState != StateOperational {
			allOperational = false
		}
		if ps.LiveState != StateMajorOutage {
			allMajor = false
		}
	}
	if knownCount == 0 {
		return StateUnknown
	}
	if allOperational {
		return StateOperational
	}
	if allMajor {
		return StateMajorOutage
	}
	return StatePartialOutage
}

func RoundPct(operational, known int) *float64 {
	if known <= 0 {
		return nil
	}
	v := math.Round((float64(operational)/float64(known))*10000.0) / 100.0
	return &v
}

func DayStatusForProject(dayStart time.Time, counters DayCounters, projectID string, incidents []Incident, now time.Time) (string, *float64) {
	known := counters.OperationalSamples + counters.PartialOutageSamples + counters.MajorOutageSamples
	if known == 0 {
		return DayStatusNoData, nil
	}
	pct := RoundPct(counters.OperationalSamples, known)

	dayStart = dayStart.UTC()
	dayEnd := dayStart.Add(24 * time.Hour)
	nowUTC := now.UTC()

	dayStatus := DayStatusOperational
	for _, inc := range incidents {
		if inc.ProjectID != projectID {
			continue
		}
		incEnd := nowUTC
		if inc.EndedAt != nil {
			incEnd = inc.EndedAt.UTC()
		}
		if incEnd.Before(inc.StartedAt) {
			incEnd = inc.StartedAt
		}
		if !intervalOverlapsDay(inc.StartedAt.UTC(), incEnd, dayStart, dayEnd) {
			continue
		}

		if len(inc.Transitions) == 0 {
			if inc.PeakSeverity == StateMajorOutage {
				return DayStatusMajorOutage, pct
			}
			dayStatus = DayStatusPartialOutage
			continue
		}

		transitions := make([]Transition, len(inc.Transitions))
		copy(transitions, inc.Transitions)
		sort.SliceStable(transitions, func(i, j int) bool {
			return transitions[i].At.Before(transitions[j].At)
		})

		hasNonOpTransition := false
		for i, tr := range transitions {
			if tr.State == StateOperational {
				continue
			}
			hasNonOpTransition = true
			segStart := tr.At.UTC()
			segEnd := incEnd
			if i+1 < len(transitions) {
				nextAt := transitions[i+1].At.UTC()
				if nextAt.Before(segEnd) {
					segEnd = nextAt
				}
			}
			if segEnd.Before(segStart) {
				segEnd = segStart
			}
			if !intervalOverlapsDay(segStart, segEnd, dayStart, dayEnd) {
				continue
			}
			if tr.State == StateMajorOutage {
				return DayStatusMajorOutage, pct
			}
			if tr.State == StatePartialOutage {
				dayStatus = DayStatusPartialOutage
			}
		}
		if !hasNonOpTransition {
			if FallbackIncidentSeverity(inc) == StateMajorOutage {
				return DayStatusMajorOutage, pct
			}
			dayStatus = DayStatusPartialOutage
		}
	}
	return dayStatus, pct
}

func intervalOverlapsDay(start, end, dayStart, dayEnd time.Time) bool {
	if !start.Before(dayEnd) {
		return false
	}
	if start.Equal(end) {
		return !start.Before(dayStart) && start.Before(dayEnd)
	}
	return end.After(dayStart)
}
