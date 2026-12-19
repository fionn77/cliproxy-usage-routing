package main

import (
	"encoding/json"
	"testing"
	"time"
)

func TestRecoveryHubRegistration(t *testing.T) {
	raw, _ := handleMethod("management.register", nil)
	var reply struct {
		Result struct {
			Routes []struct{ Method, Path string }
		}
	}
	if err := json.Unmarshal(raw, &reply); err != nil {
		t.Fatal(err)
	}
	for method, suffix := range map[string]string{"GET": "auth-files", "POST": "api-call"} {
		found := false
		for _, route := range reply.Result.Routes {
			if route.Method == method && route.Path == "/plugins/usage-routing/t3/v0/management/"+suffix {
				found = true
			}
		}
		if !found {
			t.Errorf("missing authenticated %s route for %s", method, suffix)
		}
	}
}

func TestRecoveryHubDuringMixedBlock(t *testing.T) {
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	until := now.Add(time.Hour)
	block := &limitBlock{Reason: "mixed", UntilUnix: until.Unix(), Window: "five_hour"}
	path := writeStatus(t, status{At: now.Format(time.RFC3339), Providers: []provider{
		{Name: "claude", LimitBlock: block, Accounts: []account{
			{Account: "later", Enabled: true, FiveISO: "2026-12-19T17:40:00+01:00"},
			{Account: "early", Stopped: true, BackAt: "2026-12-19T14:00:00+01:00"},
			{Account: "off"}, {Account: "indefinite", Stopped: true},
		}},
		{Name: "codex", Accounts: []account{{Account: "other", Stopped: true, BackAt: until.Format(time.RFC3339)}}},
	}})
	snap := parseSnapshot(path)
	read := func(method, path string, body []byte, at time.Time, code int) []byte {
		t.Helper()
		var env struct {
			OK     bool
			Result struct {
				StatusCode int
				Body       []byte
			}
		}
		raw := recoveryReply(method, path, body, snap, at)
		if json.Unmarshal(raw, &env) != nil || !env.OK || env.Result.StatusCode != code {
			t.Fatalf("unexpected reply: %s", raw)
		}
		return env.Result.Body
	}
	var list struct{ Files []recoveryFile }
	if json.Unmarshal(read("GET", "auth-files", nil, now, 200), &list) != nil || len(list.Files) != 1 ||
		list.Files[0].ID != "early (paused)" || list.Files[0].Provider != "claude" {
		t.Fatalf("wrong accounts: %+v", list)
	}
	call, _ := json.Marshal(map[string]string{"auth_index": list.Files[0].Index, "method": "GET", "url": claudeUsageURL})
	var response struct {
		Status int `json:"status_code"`
		Body   string
	}
	if json.Unmarshal(read("POST", "api-call", call, now, 200), &response) != nil || response.Status != 200 ||
		response.Body != `{"five_hour":{"resets_at":"2026-12-19T13:00:00Z","utilization":100}}` {
		t.Fatalf("unexpected usage: %+v", response)
	}
	read("POST", "api-call", []byte(`{"method":"POST","url":"https://example.test/"}`), now, 400)
	read("POST", "api-call", call, now.Add(11*time.Minute), 404)
	snap.at = until
	read("POST", "api-call", call, until, 404)
	snap = parseSnapshot(writeStatus(t, status{At: now.Format(time.RFC3339), Providers: []provider{
		{Name: "claude", Accounts: []account{
			{Account: "later", Enabled: true, Class: "-"},
			{Account: "early", Stopped: true, BackAt: until.Format(time.RFC3339)},
		}},
	}}))
	read("POST", "api-call", call, now, 200)
	snap = parseSnapshot(writeStatus(t, status{At: now.Format(time.RFC3339), Providers: []provider{
		{Name: "claude", Accounts: []account{
			{Account: "later", Enabled: true, Class: "ok"},
			{Account: "early", Stopped: true, BackAt: until.Format(time.RFC3339)},
		}},
	}}))
	if got := string(read("GET", "auth-files", nil, now, 200)); got != `{"files":[]}` {
		t.Fatalf("recovered account still visible: %s", got)
	}
}
