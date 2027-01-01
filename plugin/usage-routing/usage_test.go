package main

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func readUsage(t *testing.T, path string, now time.Time) (usageReport, string) {
	t.Helper()
	var env struct {
		Result struct {
			StatusCode int
			Headers    map[string][]string
			Body       []byte
		}
	}
	if err := json.Unmarshal(usageJSON(path, now), &env); err != nil {
		t.Fatal(err)
	}
	if env.Result.StatusCode != 200 || env.Result.Headers["content-type"][0] != "application/json" {
		t.Fatalf("bad reply: %+v", env.Result)
	}
	var out usageReport
	if err := json.Unmarshal(env.Result.Body, &out); err != nil {
		t.Fatal(err)
	}
	return out, string(env.Result.Body)
}

func TestUsageJSON(t *testing.T) {
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	five, week := 40.5, 0.0
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano), UsageCheckedAt: "2027-01-01T11:59:00Z", LimitsURL: "/usage-mcp",
		ConfigJSON: `{"private":"config"}`, Providers: []provider{{Name: "claude", Accounts: []account{
			{Account: "claude-work", Enabled: true, Preferred: true, FivePct: &five, FiveISO: "2027-01-01T14:00:00Z",
				FiveLimit: limitControl{On: true, Value: 0, Pace: true, PacePct: 5},
				WeekLimit: limitControl{Value: 20, Pace: true, PacePct: 7, Until: "2027-01-02T07:00:00Z"}},
			{Account: "claude-home", Stopped: true, WeekPct: &week, Reasons: []string{"weekly limit"}, Note: "back soon"},
			{Account: "claude-old"}}}}})
	out, body := readUsage(t, path, now)
	if out.Schema != 1 || out.Checked != "2027-01-01T11:59:00Z" || out.Stale || out.Problem != "" || len(out.Providers) != 1 {
		t.Fatalf("bad report: %s", body)
	}
	if out.LimitsURL != "/usage-mcp" {
		t.Errorf("limits_url is %q", out.LimitsURL)
	}
	a := out.Providers[0].Accounts
	if !a[0].On || !a[0].Next || a[0].Paused || !a[1].On || !a[1].Paused || a[1].Why != "weekly limit; back soon" || a[2].On {
		t.Errorf("bad account states: %s", body)
	}
	w := a[0].Windows
	if w[0].ID != "five_hour" || *w[0].Left != 40.5 || w[0].Limit == nil || *w[0].Limit != 0 || !w[0].KeepPace || w[0].PacePoints != 5 {
		t.Errorf("bad 5-hour window: %s", body)
	}
	if w[1].ID != "weekly" || w[1].Left != nil || w[1].Limit != nil || w[1].KeepPace {
		t.Errorf("bad weekly window: %s", body)
	}
	if strings.Contains(body, "private") {
		t.Error("the settings must stay out of the report")
	}
	if late, _ := readUsage(t, path, now.Add(time.Hour)); !late.Stale {
		t.Error("an old status is not marked stale")
	}
	none, body := readUsage(t, filepath.Join(t.TempDir(), "missing.json"), now)
	if none.Problem == "" || !strings.Contains(body, `"providers":[]`) {
		t.Errorf("missing status not reported: %s", body)
	}
}

func TestUsageJSONIsServedBesideThePage(t *testing.T) {
	raw, _ := handleMethod("management.register", nil)
	if !strings.Contains(string(raw), `"/usage.json"`) {
		t.Fatalf("resource not registered: %s", raw)
	}
	for path, want := range map[string]string{"usage.json": "application/json", "status": "text/html; charset=utf-8"} {
		raw, _ := handleMethod("management.handle", []byte(`{"Method":"GET","Path":"/v0/resource/plugins/usage-routing/`+path+`"}`))
		var env struct {
			Result struct{ Headers map[string][]string }
		}
		if json.Unmarshal(raw, &env) != nil || env.Result.Headers["content-type"][0] != want {
			t.Errorf("%s: %s", path, raw)
		}
	}
}
