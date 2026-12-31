package main

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

var limitNow = time.Date(2026, 11, 19, 17, 0, 0, 0, time.UTC)

func blockedStatus(t *testing.T, at time.Time, block *limitBlock) string {
	return writeStatus(t, status{At: at.Format(time.RFC3339Nano), Providers: []provider{
		{Name: "claude", LimitBlock: block, Accounts: []account{{Account: "claude-home", Stopped: true,
			FiveISO: limitNow.Add(2 * time.Hour).Format(time.RFC3339)}}},
		{Name: "codex", Accounts: []account{{Account: "codex-gmail", Enabled: true,
			FiveISO: limitNow.Add(3 * time.Hour).Format(time.RFC3339)}}}}})
}

func fiveHourBlock() *limitBlock {
	until := limitNow.Add(2*time.Hour + 10*time.Minute)
	return &limitBlock{Until: until.Format(time.RFC3339), UntilUnix: until.Unix(), UntilText: "19:10", Window: "five_hour",
		FiveUsed: 100, FiveResetUnix: until.Unix(), WeekUsed: 41, WeekResetUnix: until.Add(96 * time.Hour).Unix()}
}

func request(format, model string, headers map[string][]string) []byte {
	raw, _ := json.Marshal(map[string]any{"RequestID": "r1", "SourceFormat": format, "Model": model,
		"RequestedModel": model, "Headers": headers, "HostCallbackID": 7})
	return raw
}

func TestProviderOfModel(t *testing.T) {
	for model, want := range map[string]string{"claude-opus-5-5": "claude", "anthropic/claude-sonnet-5-5": "claude",
		"gpt-6.1-sol": "codex", "gpt-5.3-codex": "codex", "o4-mini": "codex", "gemini-3-pro": "", "": ""} {
		if got := providerOf(model); got != want {
			t.Errorf("providerOf(%q) = %q, want %q", model, got, want)
		}
	}
}

func TestClaudeRequestGetsAnthropicStyleLimit(t *testing.T) {
	path := blockedStatus(t, limitNow.Add(-15*time.Second), fiveHourBlock())
	resp := intercept(request("claude", "claude-opus-5-5", nil), path, limitNow)
	if !resp.Terminate || resp.StatusCode != 429 {
		t.Fatalf("not blocked: %+v", resp)
	}
	h := resp.ResponseHeaders
	for k, want := range map[string]string{"Anthropic-Ratelimit-Unified-Status": "rejected",
		"Anthropic-Ratelimit-Unified-Representative-Claim": "five_hour", "Anthropic-Ratelimit-Unified-5h-Status": "rejected",
		"Anthropic-Ratelimit-Unified-5h-Utilization": "1.00", "Anthropic-Ratelimit-Unified-7d-Status": "allowed",
		"Anthropic-Ratelimit-Unified-7d-Utilization": "0.41", "Retry-After": "7800"} {
		if got := h[k]; len(got) != 1 || got[0] != want {
			t.Errorf("%s = %v, want %s", k, got, want)
		}
	}
	var body struct {
		Type  string
		Error struct{ Type, Message string }
	}
	json.Unmarshal(resp.ResponseBody, &body)
	if body.Type != "error" || body.Error.Type != "rate_limit_error" ||
		!strings.Contains(body.Error.Message, "resets at 19:10 (reset after 2h10m0s)") || !strings.Contains(body.Error.Message, "every Claude account") {
		t.Fatalf("body: %s", resp.ResponseBody)
	}
	// The host decodes these exact keys (pluginapi.RequestInterceptResponse).
	raw, _ := json.Marshal(resp)
	for _, key := range []string{`"Terminate":true`, `"StatusCode":429`, `"ResponseHeaders":`, `"ResponseBody":"`} {
		if !strings.Contains(string(raw), key) {
			t.Fatalf("wire form lacks %s: %s", key, raw)
		}
	}
}

func TestClaudeResetDelayMatchesRetryAfter(t *testing.T) {
	for _, tc := range []struct {
		delay   time.Duration
		elapsed time.Duration
		header  string
		message string
	}{
		{time.Second, 500 * time.Millisecond, "1", "(reset after 1s)"},
		{95 * time.Second, 0, "95", "(reset after 1m35s)"},
		{49*time.Hour + 2*time.Second, 0, "176402", "(reset after 49h0m2s)"},
	} {
		block := fiveHourBlock()
		block.UntilUnix = limitNow.Add(tc.delay).Unix()
		resp := limitReply("claude", "claude", block, limitNow.Add(tc.elapsed))
		if resp.ResponseHeaders["Retry-After"][0] != tc.header || !strings.Contains(string(resp.ResponseBody), tc.message) {
			t.Errorf("%s: %s %v", tc.delay, resp.ResponseBody, resp.ResponseHeaders)
		}
	}
}

func TestOpenAIFormatGetsUsageLimitReached(t *testing.T) {
	block := fiveHourBlock()
	block.Window = "weekly"
	path := writeStatus(t, status{At: limitNow.Format(time.RFC3339Nano), Providers: []provider{{Name: "codex", LimitBlock: block}}})
	resp := intercept(request("openai-response", "gpt-6.1-sol", nil), path, limitNow)
	var body struct {
		Error struct {
			Type               string
			ResetsAt           int64 `json:"resets_at"`
			LimitWindowMinutes int   `json:"limit_window_minutes"`
		}
	}
	json.Unmarshal(resp.ResponseBody, &body)
	if resp.StatusCode != 429 || body.Error.Type != "usage_limit_reached" || body.Error.ResetsAt != block.UntilUnix ||
		body.Error.LimitWindowMinutes != 10080 || resp.ResponseHeaders["X-Codex-Primary-Window-Minutes"][0] != "300" ||
		!strings.Contains(string(resp.ResponseBody), "resets at 19:10 (in 2h 10m)") {
		t.Fatalf("codex reply: %d %s %v", resp.StatusCode, resp.ResponseBody, resp.ResponseHeaders)
	}
	// A Claude model asked for in OpenAI format gets the OpenAI shape, without Codex headers.
	path = blockedStatus(t, limitNow, fiveHourBlock())
	resp = intercept(request("openai", "claude-sonnet-5-5", nil), path, limitNow)
	if !strings.Contains(string(resp.ResponseBody), "usage_limit_reached") || resp.ResponseHeaders["X-Codex-Primary-Used-Percent"] != nil {
		t.Fatalf("openai-format claude reply: %s", resp.ResponseBody)
	}
}

func TestEverythingElsePassesThrough(t *testing.T) {
	expired := fiveHourBlock()
	expired.UntilUnix = limitNow.Add(-time.Minute).Unix()
	cases := map[string]struct {
		path  string
		model string
	}{
		"other provider unblocked": {blockedStatus(t, limitNow, fiveHourBlock()), "gpt-6.1-sol"},
		"unknown model":            {blockedStatus(t, limitNow, fiveHourBlock()), "gemini-3-pro"},
		"stale status file":        {blockedStatus(t, limitNow.Add(-11*time.Minute), fiveHourBlock()), "claude-opus-5-5"},
		"block already over":       {blockedStatus(t, limitNow, expired), "claude-opus-5-5"},
		"no block":                 {blockedStatus(t, limitNow, nil), "claude-opus-5-5"},
		"missing status file":      {"/nonexistent/status.json", "claude-opus-5-5"},
	}
	for name, c := range cases {
		resp := intercept(request("claude", c.model, nil), c.path, limitNow)
		raw, _ := json.Marshal(resp)
		if resp.Terminate || string(raw) != "{}" {
			t.Errorf("%s: %s", name, raw)
		}
	}
	if resp := intercept([]byte("not json"), cases["no block"].path, limitNow); resp.Terminate {
		t.Fatal("bad input blocked")
	}
}

func TestTestHeaderSimulatesWithoutBlockingOthers(t *testing.T) {
	path := blockedStatus(t, limitNow, nil)
	resp := intercept(request("openai-response", "gpt-6.1-sol", map[string][]string{"X-Usage-Routing-Test": {"limit"}}), path, limitNow)
	if resp.StatusCode != 429 || resp.ResponseHeaders[TestHeader][0] != "simulated" ||
		!strings.Contains(string(resp.ResponseBody), `"resets_at":`+itoa(limitNow.Add(3*time.Hour).Unix())) {
		t.Fatalf("simulation: %s %v", resp.ResponseBody, resp.ResponseHeaders)
	}
	if intercept(request("openai-response", "gpt-6.1-sol", nil), path, limitNow).Terminate {
		t.Fatal("a request without the header was blocked")
	}
}

func TestInterceptMethodsAnswerEnvelopes(t *testing.T) {
	for _, method := range []string{"request.intercept_before", "request.intercept_after"} {
		raw, ok := handleMethod(method, request("claude", "claude-opus-5-5", nil))
		if !ok || !strings.HasPrefix(string(raw), `{"ok":true,"result":{`) {
			t.Fatalf("%s: %s", method, raw)
		}
	}
}

func itoa(v int64) string { b, _ := json.Marshal(v); return string(b) }

func TestMessageNamesTheCause(t *testing.T) {
	for reason, want := range map[string]string{"": "is at the limit set on the Usage routing page",
		"account_limit": "is at the limit set", "used_up": "every Codex account has used up its allowance.",
		"mixed": "used up its allowance or is at the limit"} {
		block := fiveHourBlock()
		block.Reason = reason
		resp := limitReply("codex", "openai-response", block, limitNow)
		if !strings.Contains(string(resp.ResponseBody), want) {
			t.Errorf("%q: %s", reason, resp.ResponseBody)
		}
	}
}
