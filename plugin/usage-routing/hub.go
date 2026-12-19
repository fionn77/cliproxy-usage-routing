package main

import (
	"encoding/json"
	"strconv"
	"time"
)

// T3 joins hubs on the same origin. Its ordinary hub skips disabled accounts,
// including those temporarily paused by the controller. Advertise only the
// missing windows when no account is known to be ready. Never forward a caller's API call.
const recoveryBase = "/plugins/usage-routing/t3/v0/management/"
const claudeUsageURL = "https://api.anthropic.com/api/oauth/usage"

type pausedAccount struct {
	alias string
	until time.Time
}

type recoveryFile struct {
	ID       string `json:"id"`
	Index    string `json:"auth_index"`
	Provider string `json:"provider"`
}

func recoveryReply(method, path string, body []byte, snap statusSnapshot, now time.Time) []byte {
	files := []recoveryFile{}
	resets := make(map[string]time.Time)
	// T3 can retain an exhausted reading after the controller's usage cache
	// expires. A timed pause still has a known end even without a 429 block.
	if !snap.claudeReady && !snap.at.IsZero() && now.Sub(snap.at) <= statusMaxAge {
		for i, a := range snap.pausedClaude {
			until := a.until
			if !until.After(now) {
				continue
			}
			index := "paused-" + strconv.Itoa(i) + "-" + strconv.FormatInt(until.Unix(), 10)
			files = append(files, recoveryFile{ID: a.alias + " (paused)", Index: index, Provider: "claude"})
			resets[index] = until
		}
	}
	if method == "GET" && path == "auth-files" {
		return hubJSON(200, map[string]any{"files": files})
	}
	if method == "POST" && path == "api-call" {
		var call struct {
			Index       string `json:"auth_index"`
			Method, URL string
		}
		if json.Unmarshal(body, &call) != nil || call.Method != "GET" || call.URL != claudeUsageURL {
			return hubJSON(400, map[string]string{"error": "unsupported usage request"})
		}
		if until, ok := resets[call.Index]; ok {
			usage, _ := json.Marshal(map[string]any{
				"five_hour": map[string]any{"utilization": 100, "resets_at": until.UTC().Format(time.RFC3339Nano)},
			})
			return hubJSON(200, map[string]any{"status_code": 200, "body": string(usage)})
		}
	}
	return hubJSON(404, map[string]string{"error": "no active pause"})
}

func hubJSON(code int, payload any) []byte {
	body, _ := json.Marshal(payload)
	return okEnvelope(map[string]any{
		"StatusCode": code,
		"Headers":    map[string][]string{"content-type": {"application/json"}, "cache-control": {"no-store"}},
		"Body":       body,
	})
}
