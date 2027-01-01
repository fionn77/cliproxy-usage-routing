// usage-routing: dashboard face of the cliproxy-usage controller.
//
// The plugin never picks credentials. It declares the controller's rule switches as
// config fields, so they appear on the Management Center's Plugins page
// (stored under plugins.configs.usage-routing), and it adds a "Usage routing"
// menu page that renders the status file the controller writes after each
// run. Its one request hook (limit.go) answers like an out-of-usage provider
// while account limits have stopped every account. Routing stays with the
// controller, through credential priorities, which preserves session affinity.
//
// Resource pages are not management-authenticated, so the status file holds
// only account short names, usage percentages and reasons.
package main

/*
#include <stdint.h>
#include <stdlib.h>

typedef struct {
	void* ptr;
	size_t len;
} cliproxy_buffer;

typedef int (*cliproxy_host_call_fn)(void*, const char*, const uint8_t*, size_t, cliproxy_buffer*);
typedef void (*cliproxy_host_free_fn)(void*, size_t);

typedef struct {
	uint32_t abi_version;
	void* host_ctx;
	cliproxy_host_call_fn call;
	cliproxy_host_free_fn free_buffer;
} cliproxy_host_api;

typedef int (*cliproxy_plugin_call_fn)(char*, uint8_t*, size_t, cliproxy_buffer*);
typedef void (*cliproxy_plugin_free_fn)(void*, size_t);
typedef void (*cliproxy_plugin_shutdown_fn)(void);

typedef struct {
	uint32_t abi_version;
	cliproxy_plugin_call_fn call;
	cliproxy_plugin_free_fn free_buffer;
	cliproxy_plugin_shutdown_fn shutdown;
} cliproxy_plugin_api;

extern int cliproxyPluginCall(char*, uint8_t*, size_t, cliproxy_buffer*);
extern void cliproxyPluginFree(void*, size_t);
extern void cliproxyPluginShutdown(void);
*/
import "C"

import (
	"encoding/json"
	"os"
	"strings"
	"time"
	"unsafe"
)

const (
	abiVersion    uint32 = 1
	schemaVersion        = 6
	version              = "1.31.0"
	statusPath           = "/CLIProxyAPI/usage-status/status.json"
)

type configField struct {
	Name        string
	Type        string
	Description string
}

const sourcesHelp = ": built-in names (Codex: codex-reset.com, codex-resets.com; Claude: clauderesets.com, claude-reset.com; either: limitreset.net, agentresets.com) or the URL of any tracker's JSON API, RSS, Atom or JSON Feed, comma-separated, main source first. Every source is checked; try a new one with `cliproxy-usage resets test URL`."

const orderHelp = "accounts for new conversations, one list per usage window (set by dragging on the Usage routing page): aliases best first, comma-separated, = between accounts sharing a place. The 5-hour list decides and the weekly list breaks its ties; both empty means automatic. In the strict mode an account is skipped only while it is under the 5-hour headroom, at its limit, used up or cooling down."

const modeHelp = ": strict (default) follows it exactly; preferred starts on your order's first account but switches to another whose weekly allowance would otherwise expire unused, judged from the usage the controller records (after 3 days of it)."

// Field names match DASHBOARD_FIELDS in usage_controller/policy.py; the
// per-account limit fields come from the status file, see fields().
var configFields = []configField{
	{"controller", "boolean", "Master switch. Off: the controller still reads usage but stops changing account priorities."},
	{"usage_refresh_seconds", "integer", "Fetch fresh provider usage every 15, 30, 60, 120 or 300 seconds; 0 is manual; 1 is live (the page follows each request's usage headers every second, providers are asked every minute). Limit saves apply immediately from the latest known usage."},
	{"first_choice_claude", "string", "Your 5-hour order for Claude " + orderHelp},
	{"weekly_choice_claude", "string", "Your weekly order for Claude " + orderHelp},
	{"first_choice_codex", "string", "Your 5-hour order for Codex " + orderHelp},
	{"weekly_choice_codex", "string", "Your weekly order for Codex " + orderHelp},
	{"order_mode_claude", "string", "How your Claude order is followed" + modeHelp},
	{"order_mode_codex", "string", "How your Codex order is followed" + modeHelp},
	{"only_claude", "string", "Use only this Claude account (alias; empty for off): the controller stops the other Claude accounts and turns them back on when this ends."},
	{"only_claude_until", "string", "Use only (Claude) ends: empty (when switched off), used-up (when that account is stopped by its limits or a window is used up) or an ISO time. Cleared when it ends."},
	{"only_codex", "string", "Use only this Codex account (alias; empty for off): the controller stops the other Codex accounts and turns them back on when this ends."},
	{"only_codex_until", "string", "Use only (Codex) ends: empty (when switched off), used-up (when that account is stopped by its limits or a window is used up) or an ISO time. Cleared when it ends."},
	{"expiring_weekly_first", "boolean", "Automatic order: prefer accounts whose unused weekly allowance expires soonest."},
	{"five_hour_headroom", "boolean", "Avoid starting conversations on accounts with little 5-hour allowance left."},
	{"five_hour_min_remaining_pct", "integer", "Five-hour headroom: minimum % of the 5-hour window that must be left."},
	{"five_hour_reset_grace_minutes", "integer", "Five-hour headroom: still use an account under the minimum when its 5-hour window resets within this many minutes (0-300)."},
	{"anti_flapping", "boolean", "Automatic order: switch the preferred account only on a clear score margin, not too often."},
	{"anti_flapping_margin_pct", "integer", "Anti-flapping: switch only to an account scoring at least this % better (0-200)."},
	{"anti_flapping_min_interval_minutes", "integer", "Anti-flapping: minimum minutes between switches (0-1440)."},
	{"reset_overrides", "boolean", "Use announced early reset times entered with `cliproxy-usage override add`."},
	{"session_hold", "boolean", "Conversation hold: set the proxy's session-affinity TTL from the minutes below. Off leaves the proxy's own setting alone. Applies to every provider."},
	{"session_hold_minutes", "integer", "Conversation hold: a conversation stays on its account while it sends a request at least this often (1-10080 minutes); idle longer, it follows the current priorities. Changing it moves each open conversation to the current first account once."},
	{"reset_watch", "boolean", "Reset watch: check free public trackers for early usage resets announced on X (no X account or API)."},
	{"reset_watch_spend_reserve", "boolean", "Reset watch: while a reset is announced, pause the provider's account limits until it lands, so allowance the reset would wipe is used first."},
	{"start_windows", "boolean", "Start each account's 5-hour window by itself, with one word to the smallest model."},
	{"start_windows_when", "string", "When to start 5-hour windows: idle (whenever none is running) or daily (once a day at the time below)."},
	{"start_windows_time", "string", "Time of day for daily, HH:MM in the controller's time zone."},
	{"banked_auto_use", "boolean", "Use a banked reset automatically: when its account runs out and probably won't again before the reset expires, or else one minute before it expires."},
	{"reset_watch_codex_minutes", "integer", "Reset watch: check the Codex sources every this many minutes (0-60; 0 skips Codex)."},
	{"reset_watch_claude_minutes", "integer", "Reset watch: check the Claude sources every this many minutes (0-60; 0 skips Claude)."},
	{"reset_sources_codex", "string", "Reset watch sources for Codex" + sourcesHelp},
	{"reset_sources_claude", "string", "Reset watch sources for Claude" + sourcesHelp},
}

// fields is the rule switches plus a switch and a percentage per usage window,
// read from the status file when the proxy loads the plugin. An account added
// later appears after the next controller run and a proxy restart.
func fields(path string) []configField {
	out := []configField{configFields[0]}
	var s status
	if raw, err := os.ReadFile(path); err == nil && json.Unmarshal(raw, &s) == nil {
		for _, f := range s.LimitFields {
			out = append(out,
				configField{f.Switch, "boolean", f.Account + ": stop using this account when less than its limit is left in this window. It is turned back on after the reset; with no other account left, requests stop."},
				configField{f.Pct, "integer", f.Account + ": limit, in % left (0-100)."})
			if f.Pace != "" {
				out = append(out, configField{f.Pace, "boolean", f.Account + ": keep to pace: stop using this account while it has used more of this window than the time gone by plus the points below, and use it again as soon as time catches up."})
			}
			if f.PacePct != "" {
				out = append(out, configField{f.PacePct, "integer", f.Account + ": keep to pace: points over an even pace allowed (0-100, default 5); spend until uses it too."})
			}
			if f.Until != "" && strings.HasSuffix(f.Until, "_five_hour_pace_until") {
				out = append(out, configField{f.Until, "string", f.Account + ": spend freely until this time (ISO, e.g. 2026-11-24T07:00+01:00; empty for none) with the 5-hour allowance at 100% then: the 5-hour limits wait until it and apply again after, and no new 5-hour window starts in the last 5 hours before it."})
			} else if f.Until != "" {
				out = append(out, configField{f.Until, "string", f.Account + ": spend freely until this time (ISO, e.g. 2026-11-24T07:00+01:00; empty for none), but be within the pace points above when it comes. Afterwards Keep to pace applies as set."})
			}
		}
	}
	return append(out, configFields[1:]...)
}

type envelope struct {
	OK     bool            `json:"ok"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  *envelopeError  `json:"error,omitempty"`
}

type envelopeError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func main() {}

//export cliproxy_plugin_init
func cliproxy_plugin_init(host *C.cliproxy_host_api, plugin *C.cliproxy_plugin_api) C.int {
	if plugin == nil {
		return 1
	}
	plugin.abi_version = C.uint32_t(abiVersion)
	plugin.call = C.cliproxy_plugin_call_fn(C.cliproxyPluginCall)
	plugin.free_buffer = C.cliproxy_plugin_free_fn(C.cliproxyPluginFree)
	plugin.shutdown = C.cliproxy_plugin_shutdown_fn(C.cliproxyPluginShutdown)
	return 0
}

//export cliproxyPluginCall
func cliproxyPluginCall(method *C.char, request *C.uint8_t, requestLen C.size_t, response *C.cliproxy_buffer) C.int {
	if response != nil {
		response.ptr = nil
		response.len = 0
	}
	if method == nil {
		writeResponse(response, errorEnvelope("invalid_method", "method is required"))
		return 1
	}
	var body []byte
	if request != nil && requestLen > 0 {
		body = C.GoBytes(unsafe.Pointer(request), C.int(requestLen))
	}
	raw, ok := handleMethod(C.GoString(method), body)
	writeResponse(response, raw)
	if !ok {
		return 1
	}
	return 0
}

//export cliproxyPluginFree
func cliproxyPluginFree(ptr unsafe.Pointer, _ C.size_t) {
	if ptr != nil {
		C.free(ptr)
	}
}

//export cliproxyPluginShutdown
func cliproxyPluginShutdown() {}

func handleMethod(method string, request []byte) ([]byte, bool) {
	switch method {
	case "request.intercept_before":
		return okEnvelope(intercept(request, statusPath, time.Now())), true
	case "request.intercept_after":
		return okEnvelope(interceptResponse{}), true
	case "plugin.register", "plugin.reconfigure":
		return okEnvelope(map[string]any{
			"schema_version": schemaVersion,
			"metadata": map[string]any{
				"Name":             "usage-routing",
				"Version":          version,
				"Author":           "cliproxy-usage-routing contributors",
				"GitHubRepository": "https://github.com/fionn77/cliproxy-usage-routing",
				"ConfigFields":     fields(statusPath),
			},
			// The interceptor answers like an out-of-usage provider while limits have
			// stopped every account (limit.go); it never needs the request body.
			"capabilities": map[string]any{"management_api": true, "request_interceptor": true,
				"request_interceptor_omit_body_before": true, "request_interceptor_omit_body_after": true},
		}), true
	case "management.register":
		return okEnvelope(map[string]any{
			"routes": []map[string]string{
				{"Method": "GET", "Path": recoveryBase + "auth-files"},
				{"Method": "POST", "Path": recoveryBase + "api-call"},
			},
			"resources": []map[string]string{{
				"Path":        "/status",
				"Menu":        "Usage routing",
				"Description": "Account usage, reset times and which account new conversations start on.",
			}, {
				"Path":        usagePath, // no Menu: for other programs
				"Description": "The same usage as JSON.",
			}},
		}), true
	case "management.handle":
		var req struct {
			Method, Path string
			Body         []byte
		}
		if json.Unmarshal(request, &req) == nil {
			if path, ok := strings.CutPrefix(req.Path, "/v0/management"+recoveryBase); ok {
				now := time.Now()
				return recoveryReply(req.Method, path, req.Body, snapshot(statusPath, now), now), true
			}
		}
		if strings.HasSuffix(req.Path, "/usage-routing"+usagePath) {
			return usageJSON(statusPath, time.Now()), true
		}
		return okEnvelope(map[string]any{
			"StatusCode": 200,
			"Headers": map[string][]string{
				"content-type":            {"text/html; charset=utf-8"},
				"cache-control":           {"no-store"},
				"x-content-type-options":  {"nosniff"},
				"content-security-policy": {pageCSP},
			},
			"Body": renderPage(), // []byte marshals as base64, as the host expects
		}), true
	default:
		return errorEnvelope("unknown_method", "unknown method: "+method), false
	}
}

func okEnvelope(result any) []byte {
	raw, err := json.Marshal(result)
	if err != nil {
		return errorEnvelope("marshal_failed", err.Error())
	}
	out, _ := json.Marshal(envelope{OK: true, Result: raw})
	return out
}

func errorEnvelope(code, message string) []byte {
	raw, _ := json.Marshal(envelope{OK: false, Error: &envelopeError{Code: code, Message: message}})
	return raw
}

func writeResponse(response *C.cliproxy_buffer, raw []byte) {
	if response == nil || len(raw) == 0 {
		return
	}
	ptr := C.CBytes(raw)
	if ptr == nil {
		return
	}
	response.ptr = ptr
	response.len = C.size_t(len(raw))
}
