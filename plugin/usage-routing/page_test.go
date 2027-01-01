package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeStatus(t *testing.T, s status) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "status.json")
	raw, _ := json.Marshal(s)
	if err := os.WriteFile(path, raw, 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestRenderEscapesAndHighlightsSelected(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{
		At: now.Add(-2 * time.Minute).Format(time.RFC3339Nano), Updated: "Thu 14:00", SettingsSource: "dashboard",
		Options: []option{{Label: "Reserve floor", On: false, Detail: "x"}},
		Providers: []provider{{Name: "claude", Preferred: "claude-work", Summary: "apply",
			Accounts: []account{{Account: "claude-work", Preferred: true, Enabled: true, Priority: "100", Rank: "1", Position: 1,
				Reasons: []string{"<script>alert(1)</script>"}}}}},
	})
	out := string(render(loadStatus(path, now)))
	if strings.Contains(out, "<script>alert") {
		t.Fatal("reason was not escaped")
	}
	if !strings.Contains(out, `class="acct pref"`) || !strings.Contains(out, "Selected for new conversations") {
		t.Fatal("preferred account not marked")
	}
	if !strings.Contains(out, "No data") || !strings.Contains(out, "reset time unknown") {
		t.Fatal("missing usage not shown as unknown")
	}
	for _, old := range []string{"★ Preferred", ">Score<", "Priority <b>100"} {
		if strings.Contains(out, old) {
			t.Fatalf("redundant display %q", old)
		}
	}
	if strings.Contains(out, `class="rank"`) || strings.Contains(out, `class="grip"`) {
		t.Fatal("cards no longer carry a priority or a drag handle")
	}
	if strings.Contains(out, "more than 15 minutes old") {
		t.Fatal("fresh status shown as stale")
	}
}

func TestOrderEditorsAndReserveZone(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "claude", FirstChoiceField: "first_choice_claude", WeeklyChoiceField: "weekly_choice_claude",
			ManualOrder: true, OrderMode: "preferred", OrderModeField: "order_mode_claude", ExampleFirst: "claude-gmail", ExampleOther: "claude-work", Choices: []string{"claude-gmail", "claude-work"},
			Orders: []orderList{
				{Label: "5-hour window", Field: "first_choice_claude", Tiers: [][]orderItem{{{Account: "claude-gmail", Chosen: true}}, {{Account: "claude-work", State: "low 5h"}}}},
				{Label: "Weekly", Field: "weekly_choice_claude", Tiers: [][]orderItem{{{Account: "claude-gmail"}, {Account: "claude-work"}}}}},
			Accounts: []account{
				{Account: "claude-gmail", Enabled: true, Position: 1,
					FiveLimit: limitControl{Field: "f", PctField: "fp", On: true, Value: 15}},
				{Account: "claude-work", Enabled: true, Position: 2}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{
		`class="orders" data-choices="claude-gmail,claude-work"`,
		`data-order-field="first_choice_claude"`, `data-order-field="weekly_choice_claude"`,
		`class="chip chosen" data-key="claude-gmail"`, `claude-work <small>low 5h</small>`,
		`<div class="tier shared" data-key="place-1"><span class="place">1</span>`,
		`<span class="place">2</span>`,
		`class="link order-reset" data-order-fields="first_choice_claude,weekly_choice_claude"`,
		`data-mode-field="order_mode_claude" data-mode="strict" aria-pressed="false"`,
		`data-mode-field="order_mode_claude" data-mode="preferred" aria-pressed="true" aria-describedby="tip-preferred-claude"`,
		`<span class="tip" role="tooltip" id="tip-strict-claude"><b>Strict:</b>`,
		`Then claude-work takes over, and claude-gmail comes back`,
		`<button type="button" id="undo" title="Nothing to undo"`, `<button type="button" id="redo"`,
		`<span class="select"><select id="refresh-interval"`,
	} {
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q", want)
		}
	}
	if strings.Contains(out, "first-choice") || strings.Contains(out, `class="prio"`) {
		t.Fatal("old order editors still rendered")
	}
}

func TestMeterWidthAndPacing(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	five, week := 70.4, 123.0
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "claude", Accounts: []account{{Account: "a", Enabled: true, Class: "exhausted",
			FivePace: paceView{State: "ahead", Label: "Over pace", TimeLeft: &five},
			FivePct:  &five, WeekPct: &week, FiveAt: "Thu 17:49", FiveIn: "in 4.2h"}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{"width:70%", "70%", "width:100%", "resets Thu 17:49 · in 4.2h", "Over pace"} {
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q", want)
		}
	}
}

func TestScriptMatchesCSPAndEditorsRender(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Options: []option{{Field: "anti_flapping", Label: "Anti-flapping", On: true}},
		Providers: []provider{{Name: "claude", Accounts: []account{{Account: "claude-work", Enabled: true,
			FiveLimit: limitControl{"limit_claude_work_five_hour", "limit_claude_work_five_hour_pct", true, 15, "limit_claude_work_five_hour_pace", true,
				"limit_claude_work_five_hour_pace_pct", 8, "limit_claude_work_five_hour_pace_until", "", "", true},
			WeekLimit: limitControl{"limit_claude_work_weekly", "limit_claude_work_weekly_pct", false, 27, "limit_claude_work_weekly_pace", false,
				"limit_claude_work_weekly_pace_pct", 5, "limit_claude_work_weekly_pace_until", "2026-10-16T07:00+00:00", "Fri 07:00", false}}}}}})
	out := string(render(loadStatus(path, now)))
	start := strings.Index(out, "<script>") + len("<script>")
	end := strings.Index(out, "</script>")
	if start < len("<script>") || end < start || out[start:end] != pageScript {
		t.Fatalf("rendered script differs from pageScript, so the CSP hash would not match; page starts with %q", out[:min(len(out), 500)])
	}
	for _, want := range []string{`data-switch="limit_claude_work_five_hour"`, `data-pct="limit_claude_work_five_hour_pct"`,
		`value="15"`, " checked", `data-field="anti_flapping"`, `aria-pressed="true"`,
		`data-pace="limit_claude_work_five_hour_pace" data-saved-pace="true"`, ">Keep to pace<",
		`data-saved-pace="false"`, ">Off · keep to pace<",
		`data-pace-pct="limit_claude_work_five_hour_pace_pct" data-saved-pace-pct="8"`, `class="pace-pts" min="0" max="100" step="1" value="8"`,
		`data-until="limit_claude_work_weekly_pace_until" data-saved-until="2026-10-16T07:00&#43;00:00"`,
		">Spend freely until<", `value="07:00"`, "then on pace · Fri 07:00", "100% left then", "keeping its 5-hour allowance at 100% then",
		`data-saved-until=""`, ">Off · spend freely until a time<"} {
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q", want)
		}
	}
	if !strings.Contains(out, "[hidden]{display:none!important}") {
		t.Fatal("hidden key form and messages would still show")
	}
	if !strings.Contains(pageCSP, "script-src 'sha256-") || strings.Contains(pageCSP, "unsafe-eval") {
		t.Fatal("unexpected CSP")
	}
}

func TestStaleAndMissing(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Add(-20 * time.Minute).Format(time.RFC3339Nano)})
	if !loadStatus(path, now).Stale {
		t.Fatal("old status not stale")
	}
	v := loadStatus(filepath.Join(t.TempDir(), "missing.json"), now)
	if v.Problem == "" || !strings.Contains(string(render(v)), "No status yet") {
		t.Fatal("missing file not reported")
	}
}

func TestRegisterDeclaresFieldsAndPage(t *testing.T) {
	raw, ok := handleMethod("plugin.register", nil)
	if !ok {
		t.Fatal("register failed")
	}
	var env struct {
		OK     bool
		Result struct {
			Metadata struct {
				Name, Version, Author, GitHubRepository string
				ConfigFields                            []configField
			}
			Capabilities map[string]bool
		}
	}
	if err := json.Unmarshal(raw, &env); err != nil || !env.OK || !env.Result.Capabilities["management_api"] ||
		!env.Result.Capabilities["request_interceptor"] || !env.Result.Capabilities["request_interceptor_omit_body_before"] {
		t.Fatalf("bad register envelope: %s", raw)
	}
	// The host rejects a plugin when any of these is empty.
	m := env.Result.Metadata
	if m.Name == "" || m.Version == "" || m.Author == "" || m.GitHubRepository == "" {
		t.Fatalf("required metadata missing: %+v", m)
	}
	if len(env.Result.Metadata.ConfigFields) < len(configFields) {
		t.Fatal("config fields missing")
	}
	if _, ok := handleMethod("scheduler.pick", nil); ok {
		t.Fatal("plugin must not handle scheduling")
	}
}

func TestUseOnlyBannerAndPicker(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	only := onlyView{Field: "only_claude", UntilField: "only_claude_until", Account: "claude-home", Mode: "time",
		Until: "2026-10-16T07:00+00:00", UntilText: "Fri 07:00"}
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano), Providers: []provider{{Name: "claude", Only: only,
		Accounts: []account{{Account: "claude-home", Enabled: true}, {Account: "claude-gmail", Stopped: true, OnlyHeld: true,
			Reasons: []string{"use only claude-home"}}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{"Only <b>claude-home</b> is used until", `data-field="only_claude" data-until-field="only_claude_until"`,
		"Use all accounts", `data-account="claude-gmail" data-field="only_claude"`, "Paused while another account is used only"} {
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q", want)
		}
	}
	if strings.Contains(out, `<form class="only" data-account="claude-home"`) {
		t.Fatal("the account already used only offers itself again")
	}
}

func TestLimitFieldsFollowTheController(t *testing.T) {
	path := writeStatus(t, status{LimitFields: []limitField{{"claude-work", "limit_claude_work", "limit_claude_work_pct", "limit_claude_work_pace", "limit_claude_work_pace_pct", "limit_claude_work_pace_until"}}})
	got := fields(path)
	if len(got) != len(configFields)+5 || got[0].Name != "controller" ||
		got[4].Name != "limit_claude_work_pace_pct" || got[4].Type != "integer" ||
		got[5].Name != "limit_claude_work_pace_until" || got[5].Type != "string" ||
		got[1].Name != "limit_claude_work" || got[1].Type != "boolean" ||
		got[2].Name != "limit_claude_work_pct" || got[2].Type != "integer" ||
		got[3].Name != "limit_claude_work_pace" || got[3].Type != "boolean" {
		t.Fatalf("unexpected fields: %+v", got)
	}
	if len(fields(filepath.Join(t.TempDir(), "missing.json"))) != len(configFields) {
		t.Fatal("missing status file should leave the rule fields only")
	}
}

func TestStoppedAccountShowsLimit(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	five, limit := 9.0, 15.0
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano), Providers: []provider{{Name: "claude",
		Summary: "every account is at its limit or off: requests stop until a window resets",
		Accounts: []account{{Account: "claude-work", Class: "stopped", Stopped: true, Limit: "15%",
			LimitPct: &limit, FivePct: &five}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{"Paused at limit", "15%",
		`class="mark" style="left:15%"`, "requests stop until a window resets"} {
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q", want)
		}
	}
}

func TestReserveIsTheFillBelowTheFloor(t *testing.T) {
	for _, c := range []struct{ w, floor, want int }{{54, 10, 10}, {8, 10, 8}, {-1, 10, 0}, {100, 0, 0}, {40, -3, 0}} {
		if got := reserve(c.w, c.floor); got != c.want {
			t.Errorf("reserve(%d, %d) = %d, want %d", c.w, c.floor, got, c.want)
		}
	}
	timeLeft := 60.0
	pace := paceView{TimeLeft: &timeLeft}
	for _, c := range []struct {
		l    limitControl
		p    paceView
		want int
	}{
		{limitControl{Value: 50}, pace, 0},
		{limitControl{On: true, Value: 50}, pace, 50},
		{limitControl{On: true, Value: 50, Pace: true, PacePct: 5}, pace, 55},
		{limitControl{On: true, Value: 70, Pace: true, PacePct: 5}, pace, 70},
		{limitControl{On: true, Value: 50, Pace: true, PacePct: 5, Until: "2026-10-16T07:00+00:00"}, pace, 50},
		{limitControl{Pace: true, PacePct: 5}, paceView{}, 0},
	} {
		if got := floor(c.l, c.p); got != c.want {
			t.Errorf("floor(%+v) = %d, want %d", c.l, got, c.want)
		}
	}
}

func TestNumberIsWhatTheLimitLeavesToUse(t *testing.T) {
	now := time.Date(2026, 10, 15, 12, 0, 0, 0, time.UTC)
	five, week, time5 := 91.0, 85.0, 62.0
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "claude", Accounts: []account{{Account: "a", Enabled: true,
			FivePace: paceView{TimeLeft: &time5}, FivePct: &five, WeekPct: &week,
			FiveLimit: limitControl{Field: "f", PctField: "fp", On: true, Value: 50},
			WeekLimit: limitControl{Field: "w", PctField: "wp", Value: 15}}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{
		`<small class="held"><span class="held-n">50</span>% held back<span class="dot"> · </span></small><span class="usable">41</span>%`,
		`<small class="held" hidden><span class="held-n">0</span>% held back<span class="dot"> · </span></small><span class="usable">85</span>%`,
		`<div class="even" style="left:62%"`, `<div class="reserve" style="width:50%">`,
		`<div class="mark" style="left:50%"`, `<div class="mark off" style="left:0%"`,
		`class="limit-slider off" type="range" min="0" max="100" step="1" value="0"`} {
		if !strings.Contains(out, want) {
			t.Errorf("missing %q", want)
		}
	}
	if strings.Count(out, `class="even"`) != 1 {
		t.Error("an even pace line without a known reset")
	}
	if strings.Contains(out, "repeating-linear-gradient") {
		t.Error("stripes are back")
	}
}

func TestResetWatchLine(t *testing.T) {
	now := time.Date(2026, 10, 17, 17, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "codex", Accounts: []account{{Account: "codex-plus", Enabled: true}},
			ResetWatch: &watchView{State: "announced", Label: "Reset announced", At: "2026-10-17T16:21:13+00:00",
				AtText: "18:21", Text: "Landing <b>today</b>", Effect: "Limits paused until it lands",
				Expected: "2026-10-18T07:00:00+00:00", ExpectedText: "Sun 09:00", Countdown: "in 14 h",
				URL: "https://x.com/thsottiaux/status/2111492738025959922"}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{`class="watch announced"`, `href="https://x.com/thsottiaux/status/2111492738025959922"`,
		`rel="noopener noreferrer"`, `Reset announced <time datetime="2026-10-17T16:21:13&#43;00:00" data-f="moment">18:21</time>: “Landing &lt;b&gt;today&lt;/b&gt;”`,
		`Limits paused until it lands, expected by <time datetime="2026-10-18T07:00:00&#43;00:00" data-f="moment">Sun 09:00</time> (<time class="left" datetime="2026-10-18T07:00:00&#43;00:00" data-f="until">in 14 h</time>).`} {
		if !strings.Contains(out, want) {
			t.Fatalf("reset watch line lacks %q", want)
		}
	}
	if strings.Contains(out, `class="wsrc"`) {
		t.Fatal("source dots only when sources are down")
	}
	down := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "codex", Accounts: []account{{Account: "codex-plus", Enabled: true}},
			ResetWatch: &watchView{State: "down", Label: "Reset watch: no source has answered for over an hour",
				Sources: []watchSource{{Name: "codex-reset.com", State: "down", Title: "HTTP 503"}}}}}})
	if out := string(render(loadStatus(down, now))); !strings.Contains(out, `class="src down" title="codex-reset.com: HTTP 503"`) {
		t.Fatal("a down source is not shown")
	}
	for _, w := range []*watchView{nil, {State: "quiet"}} {
		quiet := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
			Providers: []provider{{Name: "codex", Accounts: []account{{Account: "codex-plus", Enabled: true}}, ResetWatch: w}}})
		if strings.Contains(string(render(loadStatus(quiet, now))), `class="watch`) {
			t.Fatal("no reset watch line when nothing is coming")
		}
	}
}

func TestTimesCarryTheirMomentForTheViewersZone(t *testing.T) {
	now := time.Date(2026, 10, 17, 17, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano), Updated: "Sat 17 Oct 19:00:00",
		UsageCheckedAt: "2026-10-17T17:00:00+00:00",
		Providers: []provider{{Name: "codex", Accounts: []account{{Account: "codex-plus", Enabled: true,
			FiveAt: "Sat 21:00", FiveIn: "in 2.0h", FiveISO: "2026-10-17T19:00:00+00:00"}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{
		`Usage checked <time datetime="2026-10-17T17:00:00&#43;00:00" data-f="stamp">Sat 17 Oct 19:00:00</time>`,
		`resets <time datetime="2026-10-17T19:00:00&#43;00:00" data-f="day">Sat 21:00</time> · in 2.0h`} {
		if !strings.Contains(out, want) {
			t.Fatalf("page lacks %q", want)
		}
	}
}

func TestBankedResetLineAndButton(t *testing.T) {
	now := time.Date(2026, 10, 18, 11, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "claude", Accounts: []account{
			{Account: "claude-gmail", Enabled: true, Banked: &bankedView{Available: 1, Usable: true,
				Expires: "2026-10-22T16:00:00+00:00", ExpiresText: "Thu 18:00"}},
			{Account: "claude-home", Enabled: true, Banked: &bankedView{Available: 1, Why: "usable once this account is at its limit"}},
			{Account: "claude-work", Enabled: true, Banked: &bankedView{Result: "Limits reset.", Spent: true, Nonce: "1700"}},
			{Account: "claude-none", Enabled: true}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{
		`1 banked reset <span class="bexp">expires <time datetime="2026-10-22T16:00:00&#43;00:00" data-f="moment">Thu 18:00</time></span>`,
		`<button type="button" class="banked-use" data-account="claude-gmail" data-usable="true" disabled>Use</button>`,
		`data-account="claude-home" data-usable="false" title="usable once this account is at its limit" disabled>`,
		`<span class="bwhy">usable once this account is at its limit</span>`,
		`data-banked-nonce="1700"><span class="bresult spent">Limits reset.</span>`} {
		if !strings.Contains(out, want) {
			t.Fatalf("banked line lacks %q", want)
		}
	}
	if strings.Count(out, `class="banked"`) != 3 {
		t.Fatal("an account without banked resets shows a banked line")
	}
}

func TestTurnedOffAccountOffersSignInAndEnable(t *testing.T) {
	now := time.Date(2026, 11, 19, 17, 0, 0, 0, time.UTC)
	path := writeStatus(t, status{At: now.Format(time.RFC3339Nano),
		Providers: []provider{{Name: "claude", Accounts: []account{
			{Account: "claude-gmail", Access: "refresh-revoked", Note: "access disabled: refresh credential revoked",
				Enable: &enableView{Result: "Still signed out, so it is off again.", Nonce: "1700"}},
			{Account: "claude-ended", Access: "access-ended"},
			{Account: "claude-hand"},
			{Account: "claude-held", Stopped: true},
			{Account: "claude-on", Enabled: true, Enable: &enableView{Result: "On again.", OK: true, Nonce: "1800"}}}}}})
	out := string(render(loadStatus(path, now)))
	for _, want := range []string{
		`<b>Signed out</b>`, `<a class="abtn primary" href="/management.html#/oauth" target="_blank" rel="noopener">Sign in again</a>`,
		`<button type="button" class="abtn enable-btn" data-account="claude-gmail" disabled>Enable</button>`,
		`data-enable-nonce="1700"`, `<span class="aresult">Still signed out, so it is off again.</span>`,
		`<b>No access</b>`, `<button type="button" class="abtn enable-btn primary" data-account="claude-ended" disabled>Enable</button>`,
		`<b>Turned off</b>`, `data-enable-nonce="1800" data-enable-result="On again." data-enable-ok="true"`} {
		if !strings.Contains(out, want) {
			t.Fatalf("page lacks %q", want)
		}
	}
	if strings.Count(out, `class="abtn enable-btn`) != 2 || strings.Count(out, "Sign in again</a>") != 1 {
		t.Fatal("Enable belongs on accounts that lost access only; Sign in only on signed-out ones")
	}
	// Every card has the on/off switch; on means in rotation, including paused at a limit.
	for _, want := range []string{
		`<input type="checkbox" class="acct-on" role="switch" data-account="claude-hand" aria-label="claude-hand in rotation" disabled>`,
		`<input type="checkbox" class="acct-on" role="switch" data-account="claude-held" checked aria-label="claude-held in rotation" disabled>`,
		`<input type="checkbox" class="acct-on" role="switch" data-account="claude-on" checked aria-label="claude-on in rotation" disabled>`,
		`Not used until you switch it on (top right).`} {
		if !strings.Contains(out, want) {
			t.Fatalf("page lacks %q", want)
		}
	}
	if strings.Count(out, `class="acct-on"`) != 5 {
		t.Fatal("every account card needs its on/off switch")
	}
	if strings.Contains(out, `<span class="why">access disabled`) {
		t.Fatal("the access panel replaces the raw note")
	}
}

func TestRuleListsItsSitesPerProvider(t *testing.T) {
	now := time.Date(2026, 10, 18, 17, 0, 0, 0, time.UTC)
	var o option
	if err := json.Unmarshal([]byte(`{"field":"reset_watch","label":"Reset watch","on":true,
		"inputs":[{"before":"Check Codex every","field":"reset_watch_codex_minutes","value":2,"min":0,"max":60,"after":"min"}],
		"sources":[{"provider":"Codex","off":false,"sites":[{"name":"codex-reset.com","url":"https://codex-reset.com/"}]},
		           {"provider":"Claude","off":true,"sites":[{"name":"clauderesets.com","url":"https://clauderesets.com/"}]}],
		"note":"0 skips a provider."}`), &o); err != nil {
		t.Fatal(err)
	}
	out := string(render(loadStatus(writeStatus(t, status{At: now.Format(time.RFC3339Nano), Options: []option{o}}), now)))
	for _, want := range []string{`<div class="site-group"><span class="who">Codex</span><a href="https://codex-reset.com/" target="_blank" rel="noopener noreferrer">codex-reset.com</a></div>`,
		`<div class="site-group off"><span class="who">Claude · off</span>`, `Tracker sites<span class="count">2</span></summary>`,
		`</div><p>0 skips a provider.</p></div></details>`} {
		if !strings.Contains(out, want) {
			t.Fatalf("rule card lacks %q", want)
		}
	}
}

func TestStartWindowsCard(t *testing.T) {
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	card := func(on bool, when, note string) string {
		path := writeStatus(t, status{At: now.Format(time.RFC3339Nano), Options: []option{{Field: "start_windows",
			Label: "Start 5-hour windows", On: on, Detail: "Sends one word.", Note: note, Start: &startRule{When: when, Time: "06:30"}}}})
		return string(render(loadStatus(path, now)))
	}
	daily := card(true, "daily", "claude-work: the message failed.")
	for _, want := range []string{`data-mode="idle" aria-pressed="false"`, `data-mode="daily" aria-pressed="true"`,
		`class="start-time" step="60" value="06:30"`, `<p class="problem">claude-work: the message failed.</p>`} {
		if !strings.Contains(daily, want) {
			t.Errorf("missing %q", want)
		}
	}
	if idle := card(true, "idle", ""); strings.Contains(idle, `class="start-time"`) || strings.Contains(idle, `class="problem"`) {
		t.Error("a time or a problem shown without one")
	}
	if off := card(false, "daily", ""); strings.Contains(off, `data-mode="daily"`) || !strings.Contains(off, "Sends one word.") {
		t.Error("the choices show while it is off")
	}
}
