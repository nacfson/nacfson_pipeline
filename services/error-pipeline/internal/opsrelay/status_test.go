package opsrelay

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

const expectedStatusText = `ops-relay status · 2026-11-17 09:20:31 UTC · last event 4 s ago · last metric 12 s ago
cluster   brokers 3/3   controllers 3/3 (leader 1)   under-replicated 0   offline 0
broker    1 a1-1     produce p99 6 ms   in 41 KB/s   heap 612/1024 MB   disk 71% free   cert 58 d
broker    2 a1-2     produce p99 7 ms   in 40 KB/s   heap 590/1024 MB   disk 70% free   cert 58 d
broker    3 micro-1  produce p99 11 ms  in 40 KB/s   heap 301/384 MB    disk 69% free   cert 58 d
ctrl      4 micro-2  heap 180/256 MB    disk 88% free   cert 58 d
gke       node-a slot 0  buffer 0 B / 256 MiB   handshake 21 s
gke       node-b slot 1  buffer 0 B / 256 MiB   handshake 9 s
incidents none open
`

func exampleBoard(now time.Time) *Board {
	nodes, err := ParseNodes("1=a1-1:broker+controller:1024,2=a1-2:broker+controller:1024,3=micro-1:broker:384,4=micro-2:controller:256")
	if err != nil {
		panic(err)
	}
	b := NewBoard(nodes)
	b.SetCluster(Cluster{Brokers: 3, Controllers: 3, Leader: 1})
	rows := []struct {
		vm                          string
		p99, in, heapMB, disk, cert float64
	}{
		{"a1-1", 6, 41000, 612, 0.71, 58}, {"a1-2", 7, 40000, 590, 0.70, 58},
		{"micro-1", 11, 40000, 301, 0.69, 58}, {"micro-2", 0, 0, 180, 0.88, 58},
	}
	for _, r := range rows {
		src := "vm/" + r.vm
		for name, value := range map[string]float64{
			"kafka.produce.latency_p99": r.p99, "kafka.bytes_in": r.in, "kafka.heap.used": r.heapMB * (1 << 20),
			"os.disk.free_ratio": r.disk, "cert.days_left.min": r.cert,
		} {
			b.Metric(Metric{Source: src, Metric: name, Value: value, Time: now.Add(-12 * time.Second)})
		}
	}
	b.SetSlot("node-a", 0)
	b.SetSlot("node-b", 1)
	b.Metric(Metric{Source: "gke/node-a", Metric: "wireguard.handshake_age", Value: 21, Time: now.Add(-12 * time.Second)})
	b.Metric(Metric{Source: "gke/node-b", Metric: "wireguard.handshake_age", Value: 9, Time: now.Add(-12 * time.Second)})
	b.Event(Event{Time: now.Add(-4 * time.Second)})
	return b
}

func TestStatusTextMatchesTheContractExample(t *testing.T) {
	now := time.Date(2026, 11, 17, 9, 20, 31, 0, time.UTC)
	got := exampleBoard(now).View(now, NewEngine(vms, 3, now)).Text()
	if got != expectedStatusText {
		t.Fatalf("status text:\n%s\nwant:\n%s", got, expectedStatusText)
	}
}

func TestStatusJSONCarriesTheSameData(t *testing.T) {
	now := time.Date(2026, 11, 17, 9, 20, 31, 0, time.UTC)
	raw, err := exampleBoard(now).View(now, NewEngine(vms, 3, now)).JSON()
	if err != nil {
		t.Fatal(err)
	}
	var v View
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if v.Cluster.Brokers != 3 || len(v.Nodes) != 4 || v.Nodes[2].HeapMaxMB != 384 || len(v.GKE) != 2 || v.LastEventAgeSec != 4 {
		t.Fatalf("json view = %+v", v)
	}
}

func TestStatusListsOpenIncidents(t *testing.T) {
	now := time.Date(2026, 11, 17, 9, 20, 31, 0, time.UTC)
	e := NewEngine(vms, 3, now)
	e.Event(Event{Kind: "broker.fenced", State: "down", Subject: "kafka/broker-3", VM: "micro-1", ObservedBy: "a1-1", Time: now.Add(-time.Minute)})
	text := exampleBoard(now).View(now, e).Text()
	if !strings.Contains(text, "DOWN vm/micro-1 since 09:19 — broker 3 fenced (observed by a1-1)") {
		t.Fatalf("incidents missing:\n%s", text)
	}
}
