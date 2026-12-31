package main

// Limit replies: while no account of a provider can serve because of usage
// limits (stopped by its account limit, or really used up), the proxy itself would answer "no auth available" (HTTP 503),
// which Claude Code and Codex treat as a server fault: they retry for up to
// half a minute and then show a raw error. The plugin's request interceptor
// answers such requests the way the provider does when its usage is gone
// (HTTP 429 with reset time and rate-limit headers), so each client shows its
// normal "usage limit reached" message at once.
//
// The controller decides (status file, providers[].limit_block); this file
// only reads that, matches the request's model to a provider and shapes the
// reply. Anything unexpected lets the request through unchanged. The
// interceptor runs without the request body (omit_body capabilities).

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	// The controller writes the status file every 15 seconds; an older file
	// means it is not running, so its block no longer counts.
	statusMaxAge  = 10 * time.Minute
	statusRecheck = time.Second
	// TestHeader makes the plugin answer one request as if the provider were
	// blocked, without changing anything for other requests (live tests).
	TestHeader = "X-Usage-Routing-Test"
)

type limitBlock struct {
	Until         string  `json:"until"`
	UntilUnix     int64   `json:"until_unix"`
	UntilText     string  `json:"until_text"`
	Window        string  `json:"window"` // five_hour | weekly
	Reason        string  `json:"reason"` // account_limit | used_up | mixed
	FiveUsed      float64 `json:"five_used"`
	FiveResetUnix int64   `json:"five_reset_unix"`
	WeekUsed      float64 `json:"week_used"`
	WeekResetUnix int64   `json:"week_reset_unix"`
}

// interceptRequest is the part of the host's RequestInterceptRequest used here.
type interceptRequest struct {
	SourceFormat   string
	Model          string
	RequestedModel string
	Headers        map[string][]string
}

// interceptResponse mirrors the host's RequestInterceptResponse. An empty one
// (no Headers key at all) leaves the request unchanged.
type interceptResponse struct {
	Terminate       bool                `json:",omitempty"`
	StatusCode      int                 `json:",omitempty"`
	ResponseHeaders map[string][]string `json:",omitempty"`
	ResponseBody    []byte              `json:",omitempty"` // base64 on the wire, as the host expects
}

type statusSnapshot struct {
	at           time.Time
	blocks       map[string]*limitBlock
	pausedClaude []pausedAccount
	claudeReady  bool
	soonest      map[string]time.Time // each provider's soonest 5-hour reset (test replies)
	loaded       bool
}

var statusCache struct {
	sync.Mutex
	path    string
	checked time.Time
	modTime time.Time
	size    int64
	snap    statusSnapshot
}

// snapshot reads the status file at most once a second, and again only when it changed.
func snapshot(path string, now time.Time) statusSnapshot {
	statusCache.Lock()
	defer statusCache.Unlock()
	if path != statusCache.path {
		statusCache.path, statusCache.snap = path, statusSnapshot{}
	}
	if now.Sub(statusCache.checked) < statusRecheck && statusCache.snap.loaded {
		return statusCache.snap
	}
	statusCache.checked = now
	info, err := os.Stat(path)
	if err != nil {
		statusCache.snap = statusSnapshot{loaded: true}
		return statusCache.snap
	}
	if statusCache.snap.loaded && info.ModTime().Equal(statusCache.modTime) && info.Size() == statusCache.size {
		return statusCache.snap
	}
	statusCache.modTime, statusCache.size = info.ModTime(), info.Size()
	statusCache.snap = parseSnapshot(path)
	return statusCache.snap
}

func parseSnapshot(path string) statusSnapshot {
	snap := statusSnapshot{loaded: true, blocks: map[string]*limitBlock{}, soonest: map[string]time.Time{}}
	raw, err := os.ReadFile(path)
	if err != nil {
		return snap
	}
	var s status
	if json.Unmarshal(raw, &s) != nil {
		return snap
	}
	snap.at, _ = time.Parse(time.RFC3339Nano, s.At)
	for _, p := range s.Providers {
		if p.LimitBlock != nil {
			snap.blocks[p.Name] = p.LimitBlock
		}
		for _, a := range p.Accounts {
			if p.Name == "claude" && a.Enabled && (a.Class == "ok" || a.Class == "low-5h") {
				snap.claudeReady = true
			}
			if p.Name == "claude" && a.Stopped && !a.Enabled && a.BackAt != "" {
				if until, err := time.Parse(time.RFC3339Nano, a.BackAt); err == nil {
					snap.pausedClaude = append(snap.pausedClaude, pausedAccount{a.Account, until})
				}
			}
			if at, err := time.Parse(time.RFC3339Nano, a.FiveISO); err == nil {
				if cur, ok := snap.soonest[p.Name]; !ok || at.Before(cur) {
					snap.soonest[p.Name] = at
				}
			}
		}
	}
	return snap
}

var reasoningModel = regexp.MustCompile(`^o[0-9]`)

// providerOf maps a requested model to the pooled provider that serves it.
func providerOf(models ...string) string {
	for _, m := range models {
		m = strings.ToLower(strings.TrimSpace(m))
		if i := strings.LastIndex(m, "/"); i >= 0 {
			m = m[i+1:]
		}
		switch {
		case m == "":
			continue
		case strings.HasPrefix(m, "claude") || strings.Contains(m, "opus") || strings.Contains(m, "sonnet") ||
			strings.Contains(m, "haiku") || strings.Contains(m, "fable"):
			return "claude"
		case strings.HasPrefix(m, "gpt") || strings.Contains(m, "codex") || reasoningModel.MatchString(m):
			return "codex"
		}
	}
	return ""
}

func header(h map[string][]string, name string) string {
	for k, v := range h {
		if strings.EqualFold(k, name) && len(v) > 0 {
			return strings.TrimSpace(v[0])
		}
	}
	return ""
}

// intercept decides one request. It never fails: anything unexpected passes.
func intercept(raw []byte, path string, now time.Time) interceptResponse {
	var req interceptRequest
	if json.Unmarshal(raw, &req) != nil {
		return interceptResponse{}
	}
	provider := providerOf(req.RequestedModel, req.Model)
	if provider == "" {
		return interceptResponse{}
	}
	snap := snapshot(path, now)
	block, test := activeBlock(snap, provider, now), false
	if block == nil && strings.EqualFold(header(req.Headers, TestHeader), "limit") {
		block, test = testBlock(snap, provider, now), true
	}
	if block == nil {
		return interceptResponse{}
	}
	resp := limitReply(provider, req.SourceFormat, block, now)
	if test {
		resp.ResponseHeaders[TestHeader] = []string{"simulated"}
	}
	return resp
}

func activeBlock(snap statusSnapshot, provider string, now time.Time) *limitBlock {
	block := snap.blocks[provider]
	if block == nil || snap.at.IsZero() || now.Sub(snap.at) > statusMaxAge || block.UntilUnix <= now.Unix() {
		return nil
	}
	return block
}

// testBlock is what a block would look like now: until the provider's soonest
// 5-hour reset, or in an hour when that is unknown.
func testBlock(snap statusSnapshot, provider string, now time.Time) *limitBlock {
	until := now.Add(time.Hour)
	if at, ok := snap.soonest[provider]; ok && at.After(now) {
		until = at
	}
	return &limitBlock{Until: until.Format(time.RFC3339), UntilUnix: until.Unix(), UntilText: until.Format("15:04 MST"),
		Window: "five_hour", FiveUsed: 100, FiveResetUnix: until.Unix(), WeekResetUnix: until.Add(5 * 24 * time.Hour).Unix()}
}

var providerTitle = map[string]string{"claude": "Claude", "codex": "Codex"}

func countdown(d time.Duration) string {
	m := int(d.Round(time.Minute).Minutes())
	switch {
	case m < 1:
		return "under a minute"
	case m < 60:
		return fmt.Sprintf("%dm", m)
	case m < 48*60:
		return fmt.Sprintf("%dh %dm", m/60, m%60)
	default:
		return fmt.Sprintf("%dd %dh", m/1440, (m%1440)/60)
	}
}

// limitReply shapes the 429 like the provider's own: Anthropic's error and
// unified rate-limit headers for Claude-format requests, OpenAI's
// usage_limit_reached with resets_at (what Codex reads) otherwise.
func limitReply(provider, sourceFormat string, b *limitBlock, now time.Time) interceptResponse {
	wait := time.Unix(b.UntilUnix, 0).Sub(now)
	seconds := int64(wait.Seconds())
	if seconds < 1 {
		seconds = 1
	}
	why := map[string]string{
		"used_up": "has used up its allowance",
		"mixed":   "has used up its allowance or is at the limit set on the Usage routing page",
	}[b.Reason]
	if why == "" {
		why = "is at the limit set on the Usage routing page"
	}
	resetIn := "in " + countdown(wait)
	if sourceFormat == "claude" {
		// In gateway auth mode Claude Code forwards the text of the 429 to T3.
		// T3's cooldown parser reads "(reset after XhYmZs)" from that text.
		resetIn = "reset after " + (time.Duration(seconds) * time.Second).String()
	}
	message := fmt.Sprintf("You've hit your usage limit. It resets at %s (%s): every %s account %s.",
		b.UntilText, resetIn, providerTitle[provider], why)
	h := map[string][]string{
		"Content-Type": {"application/json"},
		"Retry-After":  {strconv.FormatInt(seconds, 10)},
	}
	weekly := b.Window == "weekly"
	var body any
	if sourceFormat == "claude" {
		if provider == "claude" {
			claim, five, week := "five_hour", "rejected", "allowed"
			if weekly {
				claim, five, week = "seven_day", "allowed", "rejected"
			}
			for k, v := range map[string]string{
				"status": "rejected", "reset": strconv.FormatInt(b.UntilUnix, 10), "representative-claim": claim,
				"5h-status": five, "5h-reset": strconv.FormatInt(b.FiveResetUnix, 10),
				"5h-utilization": strconv.FormatFloat(b.FiveUsed/100, 'f', 2, 64),
				"7d-status":      week, "7d-reset": strconv.FormatInt(b.WeekResetUnix, 10),
				"7d-utilization": strconv.FormatFloat(b.WeekUsed/100, 'f', 2, 64),
				"overage-status": "rejected", "overage-disabled-reason": "org_level_disabled",
			} {
				h[http.CanonicalHeaderKey("Anthropic-Ratelimit-Unified-"+k)] = []string{v}
			}
		}
		body = map[string]any{"type": "error", "error": map[string]any{"type": "rate_limit_error", "message": message}}
	} else {
		window := 300
		if weekly {
			window = 10080
		}
		if provider == "codex" {
			for k, v := range map[string]string{
				"primary-used-percent": strconv.FormatFloat(b.FiveUsed, 'f', -1, 64), "primary-window-minutes": "300",
				"primary-reset-at":            strconv.FormatInt(b.FiveResetUnix, 10),
				"primary-reset-after-seconds": strconv.FormatInt(max(b.FiveResetUnix-now.Unix(), 0), 10),
				"secondary-used-percent":      strconv.FormatFloat(b.WeekUsed, 'f', -1, 64), "secondary-window-minutes": "10080",
				"secondary-reset-at":                   strconv.FormatInt(b.WeekResetUnix, 10),
				"secondary-reset-after-seconds":        strconv.FormatInt(max(b.WeekResetUnix-now.Unix(), 0), 10),
				"primary-over-secondary-limit-percent": "0",
			} {
				h[http.CanonicalHeaderKey("X-Codex-"+k)] = []string{v}
			}
		}
		body = map[string]any{"error": map[string]any{"type": "usage_limit_reached", "code": "usage_limit_reached",
			"message": message, "resets_at": b.UntilUnix, "resets_in_seconds": seconds, "limit_window_minutes": window}}
	}
	raw, _ := json.Marshal(body)
	return interceptResponse{Terminate: true, StatusCode: 429, ResponseHeaders: h, ResponseBody: raw}
}
